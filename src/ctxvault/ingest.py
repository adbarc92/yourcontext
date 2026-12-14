"""Stage 1 ingestion orchestrator: pluggable adapters, raw assets, and logical-ID dedupe."""

from __future__ import annotations

import os
import shutil
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from ctxvault.adapters import NormalizedDoc, SourceAdapter
from ctxvault.adapters.anthropic import AnthropicExportAdapter
from ctxvault.adapters.claude_code import ClaudeCodeAdapter
from ctxvault.adapters.documents import DocumentArtifactAdapter
from ctxvault.config import RawMode, load_config
from ctxvault.db import ArchiveDocRow, ManifestDB, ManifestEntry
from ctxvault.models import ArchiveFrontmatter, estimate_tokens_text, render_frontmatter_doc
from ctxvault.triage import _is_zip_slip
from ctxvault.vault import VaultPaths, resolve_vault_paths

DEFAULT_ADAPTERS: tuple[SourceAdapter, ...] = (
    AnthropicExportAdapter(),
    ClaudeCodeAdapter(),
    DocumentArtifactAdapter(),
)

_BINARY_ASSET_WITH_TEXT_EXTS: frozenset[str] = frozenset({".pdf", ".docx", ".doc"})


@dataclass(frozen=True)
class IngestSummary:
    """Aggregate metrics returned by `run_ingest`."""

    run_id: str
    entries_scanned: int
    docs_written: int
    superseded_count: int
    assets_stored: int
    skipped_entries: int
    errors: int


def _resolve_source_path(entry: ManifestEntry) -> Path:
    root = Path(entry.input_root)
    if entry.is_zip_member and entry.container_relpath:
        if root.is_file():
            return root
        return root / Path(entry.container_relpath)
    if root.is_file():
        return root
    return root / Path(entry.relpath)


@contextmanager
def _open_entry_stream(entry: ManifestEntry) -> Iterator[BinaryIO]:
    src_path = _resolve_source_path(entry)
    if entry.is_zip_member:
        if _is_zip_slip(entry.relpath):
            raise ValueError(f"Refusing zip-slip member: {entry.relpath}")
        with zipfile.ZipFile(src_path, "r") as zf:
            # SpooledTemporaryFile keeps zip reads seekable without blowing RAM on large members.
            import tempfile

            with zf.open(entry.relpath, "r") as member, tempfile.SpooledTemporaryFile(
                max_size=16 * 1024 * 1024
            ) as spooled:
                shutil.copyfileobj(member, spooled, length=1024 * 1024)
                spooled.seek(0)
                yield spooled  # type: ignore[misc]
        return

    with src_path.open("rb") as fh:
        yield fh


def _store_raw_asset(
    entry: ManifestEntry,
    paths: VaultPaths,
    raw_mode: RawMode,
) -> tuple[str | None, bool]:
    """Store or reference a raw asset in `00_raw/assets/<sha[:2]>/<sha><ext>`.

    Returns `(asset_ref, stored_on_disk)`.
    """
    if not entry.sha256:
        return (None, False)

    ext = "" if entry.extension == "(none)" else entry.extension.lower()
    rel_asset = f"00_raw/assets/{entry.sha256[:2]}/{entry.sha256}{ext}"

    if raw_mode == "reference":
        return (f"ref:sha256:{entry.sha256}", False)

    dest = paths.root / rel_asset
    if dest.exists():
        return (rel_asset, True)

    dest.parent.mkdir(parents=True, exist_ok=True)
    if raw_mode == "hardlink" and not entry.is_zip_member:
        src = _resolve_source_path(entry)
        try:
            os.link(src, dest)
            return (rel_asset, True)
        except OSError:
            pass

    tmp_dest = dest.with_suffix(dest.suffix + ".tmp")
    try:
        with _open_entry_stream(entry) as src_stream, tmp_dest.open("wb") as out_fh:
            shutil.copyfileobj(src_stream, out_fh, length=1024 * 1024)
        tmp_dest.replace(dest)
        return (rel_asset, True)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise


def _rank_doc(doc: NormalizedDoc) -> tuple[int, str, int, str]:
    """Ranking key for logical-ID dedupe: prefer more turns, newer updated_at, larger size."""
    return (doc.message_count, doc.updated_at, doc.size_bytes, doc.source_relpath)


def run_ingest(
    vault_dir: Path,
    *,
    raw_mode: RawMode | None = None,
    run_id: str | None = None,
    adapters: Sequence[SourceAdapter] = DEFAULT_ADAPTERS,
) -> IngestSummary:
    """Run Stage 1 ingestion from the latest triage run into `10_archive/` and `00_raw/assets/`."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `ctxvault init` first."
        )
    vault_cfg = load_config(paths.config_path)
    effective_raw_mode: RawMode = raw_mode or vault_cfg.raw_mode
    pipeline_cfg = vault_cfg.pipeline

    db = ManifestDB(paths.manifest_db_path)
    try:
        db.init_schema()
        if run_id is None:
            latest = db.latest_run()
            if latest is None:
                raise RuntimeError(
                    "No completed Stage 0 triage run found in manifest.sqlite. "
                    "Run `ctxvault triage` first."
                )
            active_run_id = latest.run_id
        else:
            active_run_id = run_id

        entries = db.iter_entries(active_run_id)
        logical_groups: dict[str, list[NormalizedDoc]] = {}
        standalone_docs: dict[str, NormalizedDoc] = {}

        entries_scanned = 0
        assets_stored = 0
        skipped_entries = 0
        errors = 0

        for entry in entries:
            if (
                entry.is_noise_dir
                or entry.is_duplicate
                or entry.adapter_bucket in {"noise_dir", "unreadable", "archive_unpacked_later"}
            ):
                skipped_entries += 1
                continue

            entries_scanned += 1
            if entry.adapter_bucket == "binary_asset":
                try:
                    _, stored = _store_raw_asset(entry, paths, effective_raw_mode)
                    if stored:
                        assets_stored += 1
                except Exception:
                    errors += 1
                continue

            needs_asset = (
                entry.extension.lower() in _BINARY_ASSET_WITH_TEXT_EXTS
                or entry.size_bytes > pipeline_cfg.max_inline_text_bytes
            )
            asset_ref: str | None = None
            if needs_asset:
                try:
                    asset_ref, stored = _store_raw_asset(entry, paths, effective_raw_mode)
                    if stored:
                        assets_stored += 1
                except Exception:
                    errors += 1

            try:
                with _open_entry_stream(entry) as stream:
                    chosen: SourceAdapter | None = None
                    for adapter in adapters:
                        stream.seek(0)
                        if adapter.can_handle(entry, stream):
                            chosen = adapter
                            break
                    if chosen is None:
                        skipped_entries += 1
                        continue
                    stream.seek(0)
                    for doc in chosen.extract(
                        entry, stream, config=pipeline_cfg, asset_ref=asset_ref
                    ):
                        if doc.logical_id:
                            logical_groups.setdefault(doc.logical_id, []).append(doc)
                        else:
                            standalone_docs[doc.doc_id] = doc
            except Exception:
                errors += 1

        winners: list[NormalizedDoc] = list(standalone_docs.values())
        superseded_count = 0

        for logical_id, candidates in logical_groups.items():
            ranked = sorted(candidates, key=_rank_doc, reverse=True)
            winner = ranked[0]
            winners.append(winner)
            for loser in ranked[1:]:
                superseded_count += 1
                db.record_superseded_source(
                    logical_id=logical_id,
                    canonical_doc_id=winner.doc_id,
                    source_hash=loser.source_hash,
                    source_relpath=loser.source_relpath,
                )

        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        docs_written = 0
        for doc in sorted(winners, key=lambda d: d.doc_id):
            token_est = estimate_tokens_text(doc.body_markdown)
            frontmatter = ArchiveFrontmatter(
                id=doc.doc_id,
                logical_id=doc.logical_id,
                source_type=doc.source_type,
                source_hash=doc.source_hash,
                source_relpath=doc.source_relpath,
                created_at=doc.created_at,
                updated_at=doc.updated_at,
                title=doc.title,
                signal_tier="B",
                token_estimate=token_est,
                needs_ocr=doc.needs_ocr,
                asset_ref=doc.asset_ref,
            )
            rendered = render_frontmatter_doc(
                frontmatter.model_dump(mode="python"), doc.body_markdown
            )
            archive_rel = f"{doc.archive_subdir}/{doc.doc_id}.md"
            out_path = paths.archive_dir / archive_rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered, encoding="utf-8")
            docs_written += 1

            db.upsert_archive_doc(
                ArchiveDocRow(
                    doc_id=doc.doc_id,
                    logical_id=doc.logical_id,
                    source_type=doc.source_type,
                    archive_relpath=archive_rel,
                    source_hash=doc.source_hash,
                    source_relpath=doc.source_relpath,
                    created_at=doc.created_at,
                    updated_at=doc.updated_at,
                    title=doc.title,
                    signal_tier="B",
                    token_estimate=token_est,
                    needs_ocr=doc.needs_ocr,
                    asset_ref=doc.asset_ref,
                    message_count=doc.message_count,
                    size_bytes=doc.size_bytes,
                    ingested_at=now_iso,
                )
            )
    finally:
        db.close()

    return IngestSummary(
        run_id=active_run_id,
        entries_scanned=entries_scanned,
        docs_written=docs_written,
        superseded_count=superseded_count,
        assets_stored=assets_stored,
        skipped_entries=skipped_entries,
        errors=errors,
    )
