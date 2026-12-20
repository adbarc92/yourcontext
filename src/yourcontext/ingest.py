"""Stage 1 ingestion orchestrator: streaming adapters, raw assets, and logical-ID dedupe."""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from yourcontext.adapters import NormalizedDoc, SourceAdapter
from yourcontext.adapters.anthropic import AnthropicExportAdapter
from yourcontext.adapters.chatgpt import ChatGPTExportAdapter
from yourcontext.adapters.claude_code import ClaudeCodeAdapter
from yourcontext.adapters.documents import DocumentArtifactAdapter
from yourcontext.adapters.gemini import GeminiTakeoutAdapter
from yourcontext.config import RawMode, load_config
from yourcontext.db import ArchiveDocRow, ManifestDB, ManifestEntry
from yourcontext.models import ArchiveFrontmatter, estimate_tokens_text, render_frontmatter_doc
from yourcontext.progress import ProgressCallback
from yourcontext.triage import _is_zip_slip
from yourcontext.vault import VaultPaths, resolve_vault_paths

DEFAULT_ADAPTERS: tuple[SourceAdapter, ...] = (
    AnthropicExportAdapter(),
    ClaudeCodeAdapter(),
    ChatGPTExportAdapter(),
    GeminiTakeoutAdapter(),
    DocumentArtifactAdapter(),
)

_BINARY_ASSET_WITH_TEXT_EXTS: frozenset[str] = frozenset({".pdf", ".docx", ".doc"})
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")
_INMEMORY_ZIP_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_CACHED_ZIP_HANDLES = 32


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


@dataclass(frozen=True)
class _LogicalWinnerMeta:
    """Lightweight rank metadata kept in RAM for incremental logical-ID deduplication."""

    doc_id: str
    message_count: int
    updated_at: str
    size_bytes: int
    source_relpath: str
    source_hash: str

    def rank_key(self) -> tuple[int, str, int, str]:
        return (self.message_count, self.updated_at, self.size_bytes, self.source_relpath)


def _resolve_source_path(entry: ManifestEntry) -> Path:
    root = Path(entry.input_root)
    if entry.is_zip_member and entry.container_relpath:
        if root.is_file():
            return root
        return root / Path(entry.container_relpath)
    if root.is_file():
        return root
    return root / Path(entry.relpath)


def _find_zip_member_info(zf: zipfile.ZipFile, normalized_relpath: str) -> zipfile.ZipInfo:
    """Find zip member even when Windows-created zips store backslash separators."""
    try:
        return zf.getinfo(normalized_relpath)
    except KeyError:
        for info in zf.infolist():
            if info.filename.replace("\\", "/") == normalized_relpath:
                return info
        raise KeyError(f"Zip member not found: {normalized_relpath}") from None


class _ZipHandleCache:
    """Bounded cache of open `ZipFile` handles plus normalized member maps for one run."""

    def __init__(self, max_handles: int = _MAX_CACHED_ZIP_HANDLES) -> None:
        self._max_handles = max(1, max_handles)
        self._handles: dict[Path, tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo]]] = {}

    def get(self, src_path: Path) -> tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo]]:
        cached = self._handles.get(src_path)
        if cached is not None:
            return cached
        zf = zipfile.ZipFile(src_path, "r")
        normalized: dict[str, zipfile.ZipInfo] = {}
        for info in zf.infolist():
            # First match wins, mirroring the linear fallback scan in `_find_zip_member_info`.
            normalized.setdefault(info.filename.replace("\\", "/"), info)
        if len(self._handles) >= self._max_handles:
            oldest = next(iter(self._handles))
            self._handles.pop(oldest)[0].close()
        cached = (zf, normalized)
        self._handles[src_path] = cached
        return cached

    def close(self) -> None:
        handles = list(self._handles.values())
        self._handles.clear()
        for zf, _ in handles:
            with suppress(Exception):
                zf.close()


def _lookup_zip_member_info(
    zf: zipfile.ZipFile,
    normalized: dict[str, zipfile.ZipInfo],
    normalized_relpath: str,
) -> zipfile.ZipInfo:
    try:
        return zf.getinfo(normalized_relpath)
    except KeyError:
        info = normalized.get(normalized_relpath)
        if info is None:
            raise KeyError(f"Zip member not found: {normalized_relpath}") from None
        return info


@contextmanager
def _zip_member_stream(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> Iterator[BinaryIO]:
    if info.file_size <= _INMEMORY_ZIP_MEMBER_BYTES:
        with io.BytesIO(zf.read(info)) as buf:
            yield buf
        return
    with tempfile.SpooledTemporaryFile(max_size=_INMEMORY_ZIP_MEMBER_BYTES) as spooled:
        with zf.open(info, "r") as member:
            shutil.copyfileobj(member, spooled, length=1024 * 1024)
        spooled.seek(0)
        yield spooled  # type: ignore[misc]


@contextmanager
def _open_entry_stream(
    entry: ManifestEntry,
    zip_cache: _ZipHandleCache | None = None,
) -> Iterator[BinaryIO]:
    src_path = _resolve_source_path(entry)
    if entry.is_zip_member:
        if _is_zip_slip(entry.relpath):
            raise ValueError(f"Refusing zip-slip member: {entry.relpath}")
        if zip_cache is not None:
            cached_zf, normalized = zip_cache.get(src_path)
            info = _lookup_zip_member_info(cached_zf, normalized, entry.relpath)
            with _zip_member_stream(cached_zf, info) as stream:
                yield stream
            return
        with zipfile.ZipFile(src_path, "r") as zf:
            info = _find_zip_member_info(zf, entry.relpath)
            with _zip_member_stream(zf, info) as stream:
                yield stream
        return

    with src_path.open("rb") as fh:
        yield fh


def _sanitize_asset_ext(extension: str) -> str:
    lower = extension.lower()
    if lower == "(none)":
        return ""
    if _SAFE_EXT_RE.match(lower):
        return lower
    cleaned = re.sub(r"[^a-z0-9]", "", lower)
    return f".{cleaned[:12]}" if cleaned else ""


def _store_raw_asset(
    entry: ManifestEntry,
    paths: VaultPaths,
    raw_mode: RawMode,
    *,
    existing_stream: BinaryIO | None = None,
    zip_cache: _ZipHandleCache | None = None,
) -> tuple[str | None, bool]:
    """Store or reference a raw asset in `00_raw/assets/<sha[:2]>/<sha><ext>`.

    Returns `(asset_ref, stored_on_disk)`.
    """
    if not entry.sha256:
        return (None, False)

    ext = _sanitize_asset_ext(entry.extension)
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
        if existing_stream is not None:
            existing_stream.seek(0)
            with tmp_dest.open("wb") as out_fh:
                shutil.copyfileobj(existing_stream, out_fh, length=1024 * 1024)
            existing_stream.seek(0)
        else:
            with (
                _open_entry_stream(entry, zip_cache) as src_stream,
                tmp_dest.open("wb") as out_fh,
            ):
                shutil.copyfileobj(src_stream, out_fh, length=1024 * 1024)
        tmp_dest.replace(dest)
        return (rel_asset, True)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise


def _write_archive_doc(
    doc: NormalizedDoc,
    paths: VaultPaths,
    db: ManifestDB,
    now_iso: str,
) -> None:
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
    rendered = render_frontmatter_doc(frontmatter.model_dump(mode="python"), doc.body_markdown)
    archive_rel = f"{doc.archive_subdir}/{doc.doc_id}.md"
    out_path = paths.archive_dir / archive_rel
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")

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
        ),
        commit=False,
    )


def run_ingest(
    vault_dir: Path,
    *,
    raw_mode: RawMode | None = None,
    run_id: str | None = None,
    adapters: Sequence[SourceAdapter] = DEFAULT_ADAPTERS,
    on_progress: ProgressCallback | None = None,
) -> IngestSummary:
    """Run Stage 1 streaming ingestion from triage into `10_archive/` and `00_raw/assets/`."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
        )
    vault_cfg = load_config(paths.config_path)
    effective_raw_mode: RawMode = raw_mode or vault_cfg.raw_mode
    pipeline_cfg = vault_cfg.pipeline

    db = ManifestDB(paths.manifest_db_path)
    error_lines: list[str] = []
    zip_cache = _ZipHandleCache()
    try:
        db.init_schema()
        if run_id is None:
            latest = db.latest_run()
            if latest is None:
                raise RuntimeError(
                    "No completed Stage 0 triage run found in manifest.sqlite. "
                    "Run `yourcontext triage` first."
                )
            active_run_id = latest.run_id
        else:
            if not db.has_run(run_id):
                raise ValueError(f"Triage run ID not found in manifest.sqlite: {run_id}")
            active_run_id = run_id

        # Pre-seed logical-ID winners from existing archive_docs so re-ingests never downgrade
        logical_winners: dict[str, _LogicalWinnerMeta] = {}
        for existing in db.list_archive_docs():
            if existing.logical_id:
                logical_winners[existing.logical_id] = _LogicalWinnerMeta(
                    doc_id=existing.doc_id,
                    message_count=existing.message_count,
                    updated_at=existing.updated_at,
                    size_bytes=existing.size_bytes,
                    source_relpath=existing.source_relpath,
                    source_hash=existing.source_hash,
                )

        entries = db.iter_entries(active_run_id)
        total_entries = len(entries)
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        entries_scanned = 0
        written_doc_ids: set[str] = set()
        superseded_count = 0
        assets_stored = 0
        skipped_entries = 0
        errors = 0
        pending_db_ops = 0

        for idx, entry in enumerate(entries, start=1):
            if on_progress is not None and (idx == 1 or idx % 50 == 0 or idx == total_entries):
                on_progress(idx, total_entries, entry.relpath)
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
                    _, stored = _store_raw_asset(
                        entry, paths, effective_raw_mode, zip_cache=zip_cache
                    )
                    if stored:
                        assets_stored += 1
                except Exception as exc:
                    errors += 1
                    error_lines.append(f"asset {entry.relpath}: {exc}")
                continue

            needs_asset = (
                entry.extension.lower() in _BINARY_ASSET_WITH_TEXT_EXTS
                or entry.size_bytes > pipeline_cfg.max_inline_text_bytes
            )

            try:
                with _open_entry_stream(entry, zip_cache) as stream:
                    asset_ref: str | None = None
                    if needs_asset:
                        try:
                            asset_ref, stored = _store_raw_asset(
                                entry,
                                paths,
                                effective_raw_mode,
                                existing_stream=stream if entry.is_zip_member else None,
                                zip_cache=zip_cache,
                            )
                            if stored:
                                assets_stored += 1
                        except Exception as exc:
                            errors += 1
                            error_lines.append(f"asset {entry.relpath}: {exc}")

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
                            cand_meta = _LogicalWinnerMeta(
                                doc_id=doc.doc_id,
                                message_count=doc.message_count,
                                updated_at=doc.updated_at,
                                size_bytes=doc.size_bytes,
                                source_relpath=doc.source_relpath,
                                source_hash=doc.source_hash,
                            )
                            prev = logical_winners.get(doc.logical_id)
                            if prev is None:
                                logical_winners[doc.logical_id] = cand_meta
                                _write_archive_doc(doc, paths, db, now_iso)
                                written_doc_ids.add(doc.doc_id)
                            elif cand_meta.rank_key() > prev.rank_key():
                                logical_winners[doc.logical_id] = cand_meta
                                _write_archive_doc(doc, paths, db, now_iso)
                                written_doc_ids.add(doc.doc_id)
                                if prev.source_hash != cand_meta.source_hash:
                                    superseded_count += 1
                                    db.record_superseded_source(
                                        logical_id=doc.logical_id,
                                        canonical_doc_id=doc.doc_id,
                                        source_hash=prev.source_hash,
                                        source_relpath=prev.source_relpath,
                                        commit=False,
                                    )
                            else:
                                if cand_meta.source_hash != prev.source_hash:
                                    superseded_count += 1
                                    db.record_superseded_source(
                                        logical_id=doc.logical_id,
                                        canonical_doc_id=prev.doc_id,
                                        source_hash=cand_meta.source_hash,
                                        source_relpath=cand_meta.source_relpath,
                                        commit=False,
                                    )
                        else:
                            _write_archive_doc(doc, paths, db, now_iso)
                            written_doc_ids.add(doc.doc_id)

                        pending_db_ops += 1
                        if pending_db_ops >= 250:
                            db.commit()
                            pending_db_ops = 0
            except Exception as exc:
                errors += 1
                error_lines.append(f"ingest {entry.relpath}: {exc}")

        db.commit()
    finally:
        zip_cache.close()
        db.close()

    if error_lines:
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = paths.logs_dir / f"ingest-{active_run_id}.log"
        log_path.write_text("\n".join(error_lines) + "\n", encoding="utf-8")

    return IngestSummary(
        run_id=active_run_id,
        entries_scanned=entries_scanned,
        docs_written=len(written_doc_ids),
        superseded_count=superseded_count,
        assets_stored=assets_stored,
        skipped_entries=skipped_entries,
        errors=errors,
    )
