"""Stage 3a checkpointed claim extraction from Tier A/B archive docs into claims.jsonl."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from yourcontext.config import LlmConfig, load_config
from yourcontext.db import ArchiveDocRow, ManifestDB, StateDB
from yourcontext.llm import LlmClientError, LocalLlmClient, chunk_text
from yourcontext.models import (
    Claim,
    ClaimKind,
    SignalTier,
    SubjectKind,
    deterministic_claim_id,
    parse_frontmatter_doc,
)
from yourcontext.progress import ProgressCallback
from yourcontext.security import validate_loopback_url
from yourcontext.vault import resolve_vault_paths

_EXTRACT_SYSTEM_PROMPT = """You extract durable personal context claims from archived notes.
Return ONLY valid JSON matching this schema:
{
  "claims": [
    {
      "subject": "Canonical project, topic, entity, or 'Profile'/'Preferences'",
      "subject_kind": "profile|preferences|project|topic|entity|general",
      "kind": "preference|profile|rule|project_fact|decision|entity_fact|topic_note|workflow",
      "statement": "Concise, self-contained factual statement or standing rule.",
      "entities": ["NamedTool", "ProjectName"],
      "confidence": 0.0 to 1.0,
      "valid_from": "YYYY-MM-DD or null",
      "replaces_previous": false,
      "evidence_quote": "Short verbatim excerpt supporting the claim."
    }
  ]
}
Extract only durable facts, standing preferences, rules, project context, or key decisions.
If the chunk has no durable context, return {"claims": []}."""

EXTRACT_PROMPT_VERSION = (
    "ext_" + hashlib.sha256(_EXTRACT_SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:10]
)

_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


class _ExtractedClaimDraft(BaseModel):
    subject: str
    subject_kind: SubjectKind = "general"
    kind: ClaimKind = "topic_note"
    statement: str
    entities: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    valid_from: str | None = None
    replaces_previous: bool = False
    evidence_quote: str = ""


class _ExtractionResponse(BaseModel):
    claims: list[_ExtractedClaimDraft] = Field(default_factory=list)


@dataclass(frozen=True)
class ExtractSummary:
    """Metrics returned by `run_extract`."""

    model_id: str
    prompt_version: str
    docs_selected: int
    chunks_processed: int
    chunks_skipped: int
    chunks_failed: int
    claims_extracted: int


def _normalize_valid_from(raw: str | None, fallback: str | None) -> str | None:
    """Validate strictly as `YYYY-MM-DD` (rejecting LLM placeholders like 'null'/'unknown')."""
    for candidate in (raw, fallback):
        if isinstance(candidate, str):
            m = _ISO_DATE_RE.match(candidate.strip())
            if m:
                date_str = m.group(1)
                try:
                    datetime.strptime(date_str, "%Y-%m-%d")
                    return date_str
                except ValueError:
                    continue
    return None


def _append_claims(claims_path: Path, new_claims: list[Claim]) -> None:
    if not new_claims:
        return
    claims_path.parent.mkdir(parents=True, exist_ok=True)
    with claims_path.open("a", encoding="utf-8") as fh:
        for claim in new_claims:
            fh.write(claim.model_dump_json() + "\n")


def _compact_claims_file(
    claims_path: Path,
    *,
    replaced_chunks: set[tuple[str, int]],
    fresh_claims: dict[str, Claim],
) -> None:
    """Compact/dedupe `claims.jsonl` once at run end, removing stale claims from forced chunks."""
    if not claims_path.is_file() and not fresh_claims:
        return
    kept: dict[str, Claim] = {}
    if claims_path.is_file():
        # Iterate lines directly; str.splitlines() would also split on U+2028/U+2029.
        with claims_path.open(encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    claim = Claim.model_validate_json(stripped)
                except ValueError:
                    continue
                if (claim.doc_id, claim.chunk_idx) in replaced_chunks:
                    continue
                kept[claim.id] = claim
    kept.update(fresh_claims)

    claims_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = claims_path.with_suffix(".jsonl.tmp")
    lines = [kept[cid].model_dump_json() for cid in sorted(kept.keys())]
    tmp_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")

    # Retry replace briefly on Windows NTFS in case AV/indexer holds a transient lock
    for attempt in range(5):
        try:
            tmp_path.replace(claims_path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


def _load_doc_chunks(
    doc: ArchiveDocRow,
    archive_dir: Path,
    max_chunk_tokens: int,
) -> tuple[dict[str, Any], list[str]] | None:
    archive_path = archive_dir / doc.archive_relpath
    if not archive_path.is_file():
        return None
    meta, body = parse_frontmatter_doc(archive_path.read_text(encoding="utf-8"))
    chunks = chunk_text(body, max_chunk_tokens=max_chunk_tokens)
    return (meta, chunks)


def _doc_all_chunks_done(
    doc: ArchiveDocRow,
    archive_dir: Path,
    max_chunk_tokens: int,
    state_db: StateDB,
    model_id: str,
) -> tuple[bool, int, tuple[dict[str, Any], list[str]] | None]:
    loaded = _load_doc_chunks(doc, archive_dir, max_chunk_tokens)
    if loaded is None:
        return (True, 0, None)
    _meta, chunks = loaded
    if not chunks:
        return (True, 0, loaded)
    for idx in range(len(chunks)):
        cp = state_db.get_checkpoint(doc.doc_id, idx, EXTRACT_PROMPT_VERSION, model_id)
        if cp is None or cp.status != "done":
            return (False, len(chunks), loaded)
    return (True, len(chunks), loaded)


def run_extract(
    vault_dir: Path,
    *,
    tiers: Sequence[SignalTier] = ("A", "B"),
    limit: int | None = None,
    force: bool = False,
    concurrency: int = 4,
    base_url: str | None = None,
    model: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> ExtractSummary:
    """Run Stage 3a checkpointed claim extraction against the local loopback LLM server.

    *on_progress* (if given) is called as `(completed_docs, total_docs, label)` while working
    through the selected docs (with per-chunk label updates), ending with `(total, total, ...)`
    whenever any docs were selected.
    """
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
        )
    vault_cfg = load_config(paths.config_path)
    resolved_url = validate_loopback_url(base_url or vault_cfg.llm.base_url)
    llm_cfg = LlmConfig(
        base_url=resolved_url,
        model=model or vault_cfg.llm.model,
        max_context_tokens=vault_cfg.llm.max_context_tokens,
        output_reserve_tokens=vault_cfg.llm.output_reserve_tokens,
        timeout_seconds=vault_cfg.llm.timeout_seconds,
    )

    # Reserve prompt overhead + repair feedback margin + output reserve
    max_chunk_tokens = max(
        256, llm_cfg.max_context_tokens - llm_cfg.output_reserve_tokens - 1536
    )

    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        manifest_db.init_schema()
        all_docs = manifest_db.list_archive_docs(tiers=list(tiers))
    finally:
        manifest_db.close()

    state_db = StateDB(paths.state_db_path)
    chunks_processed = 0
    chunks_skipped = 0
    chunks_failed = 0
    claims_extracted = 0
    replaced_chunks: set[tuple[str, int]] = set()
    fresh_claims: dict[str, Claim] = {}
    docs_selected = 0

    try:
        state_db.init_schema()
        with LocalLlmClient(llm_cfg) as client:
            model_id = client.resolve_model()

            # Select docs: when --limit is set and not --force, advance past already-completed docs
            selected_docs: list[tuple[ArchiveDocRow, tuple[dict[str, Any], list[str]] | None]] = []
            for doc in all_docs:
                cached_loaded: tuple[dict[str, Any], list[str]] | None = None
                if not force and limit is not None:
                    all_done, chunk_count, cached_loaded = _doc_all_chunks_done(
                        doc, paths.archive_dir, max_chunk_tokens, state_db, model_id
                    )
                    if all_done:
                        chunks_skipped += chunk_count
                        continue
                selected_docs.append((doc, cached_loaded))
                if limit is not None and len(selected_docs) >= limit:
                    break

            docs_selected = len(selected_docs)

            def _report(done_docs: int, label: str) -> None:
                if on_progress is not None:
                    on_progress(done_docs, docs_selected, label)

            def _extract_chunk(
                doc: ArchiveDocRow,
                chunk_idx: int,
                total_chunks: int,
                chunk: str,
            ) -> tuple[int, _ExtractionResponse | LlmClientError]:
                user_prompt = (
                    f"Document ID: {doc.doc_id}\n"
                    f"Title: {doc.title}\n"
                    f"Source Type: {doc.source_type}\n"
                    f"Updated At: {doc.updated_at}\n"
                    f"Chunk: {chunk_idx + 1}/{total_chunks}\n\n"
                    f"--- CONTENT ---\n{chunk}"
                )
                try:
                    response = client.complete_json(
                        _EXTRACT_SYSTEM_PROMPT,
                        user_prompt,
                        _ExtractionResponse,
                        retries=1,
                    )
                    return (chunk_idx, response)
                except LlmClientError as exc:
                    return (chunk_idx, exc)

            effective_concurrency = max(1, concurrency)
            pool = (
                ThreadPoolExecutor(max_workers=effective_concurrency)
                if effective_concurrency > 1
                else None
            )
            try:
                for doc_idx, (doc, cached_loaded) in enumerate(selected_docs):
                    doc_label = doc.title or doc.doc_id
                    loaded = (
                        cached_loaded
                        if cached_loaded is not None
                        else _load_doc_chunks(doc, paths.archive_dir, max_chunk_tokens)
                    )
                    if loaded is None:
                        _report(doc_idx + 1, doc_label)
                        continue
                    meta, chunks = loaded
                    if not chunks:
                        _report(doc_idx + 1, doc_label)
                        continue

                    raw_valid = str(meta.get("updated_at") or meta.get("created_at") or "")[:10]
                    default_valid_from: str | None = _normalize_valid_from(raw_valid, None)

                    pending: list[tuple[int, str]] = []
                    for chunk_idx, chunk in enumerate(chunks):
                        if not force:
                            cp = state_db.get_checkpoint(
                                doc.doc_id, chunk_idx, EXTRACT_PROMPT_VERSION, model_id
                            )
                            if cp is not None and cp.status == "done":
                                chunks_skipped += 1
                                continue
                        pending.append((chunk_idx, chunk))

                    if not pending:
                        _report(doc_idx + 1, doc_label)
                        continue

                    results: list[tuple[int, _ExtractionResponse | LlmClientError]] = []
                    if pool is not None and len(pending) > 1:
                        if len(chunks) > 1:
                            _report(doc_idx, f"{doc_label} [{len(pending)}/{len(chunks)}]")
                        futures = [
                            pool.submit(_extract_chunk, doc, c_idx, len(chunks), c_text)
                            for c_idx, c_text in pending
                        ]
                        for fut in futures:
                            results.append(fut.result())
                    else:
                        for c_idx, c_text in pending:
                            if len(chunks) > 1:
                                _report(doc_idx, f"{doc_label} [{c_idx + 1}/{len(chunks)}]")
                            results.append(_extract_chunk(doc, c_idx, len(chunks), c_text))

                    doc_claims_to_append: list[Claim] = []
                    for chunk_idx, outcome in results:
                        if isinstance(outcome, LlmClientError):
                            chunks_failed += 1
                            state_db.upsert_checkpoint(
                                doc_id=doc.doc_id,
                                chunk_idx=chunk_idx,
                                prompt_version=EXTRACT_PROMPT_VERSION,
                                model_id=model_id,
                                status="failed",
                                claims_count=0,
                                error_message=str(outcome)[:500],
                                commit=False,
                            )
                            continue

                        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                        chunk_claims: list[Claim] = []
                        for draft in outcome.claims:
                            stmt = draft.statement.strip()
                            subj = draft.subject.strip()
                            if not stmt or not subj:
                                continue
                            cid = deterministic_claim_id(
                                doc.doc_id, chunk_idx, subj, draft.kind, stmt
                            )
                            claim = Claim(
                                id=cid,
                                doc_id=doc.doc_id,
                                chunk_idx=chunk_idx,
                                source_archive=f"10_archive/{doc.archive_relpath}",
                                subject=subj,
                                subject_kind=draft.subject_kind,
                                kind=draft.kind,
                                statement=stmt,
                                entities=[e.strip() for e in draft.entities if e.strip()],
                                confidence=draft.confidence,
                                valid_from=_normalize_valid_from(
                                    draft.valid_from, default_valid_from
                                ),
                                replaces_previous=draft.replaces_previous,
                                evidence_quote=draft.evidence_quote.strip(),
                                extracted_at=now_iso,
                                model_id=model_id,
                                prompt_version=EXTRACT_PROMPT_VERSION,
                            )
                            chunk_claims.append(claim)
                            fresh_claims[claim.id] = claim

                        if force:
                            replaced_chunks.add((doc.doc_id, chunk_idx))
                        else:
                            doc_claims_to_append.extend(chunk_claims)

                        state_db.upsert_checkpoint(
                            doc_id=doc.doc_id,
                            chunk_idx=chunk_idx,
                            prompt_version=EXTRACT_PROMPT_VERSION,
                            model_id=model_id,
                            status="done",
                            claims_count=len(chunk_claims),
                            commit=False,
                        )
                        chunks_processed += 1
                        claims_extracted += len(chunk_claims)

                    if doc_claims_to_append:
                        _append_claims(paths.claims_path, doc_claims_to_append)
                    state_db.commit()
                    _report(doc_idx + 1, doc_label)
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)

        # Compact once at end of run when forced chunks were replaced or new claims were appended
        if replaced_chunks or fresh_claims:
            _compact_claims_file(
                paths.claims_path,
                replaced_chunks=replaced_chunks,
                fresh_claims=fresh_claims,
            )
    finally:
        state_db.close()

    return ExtractSummary(
        model_id=model_id,
        prompt_version=EXTRACT_PROMPT_VERSION,
        docs_selected=docs_selected,
        chunks_processed=chunks_processed,
        chunks_skipped=chunks_skipped,
        chunks_failed=chunks_failed,
        claims_extracted=claims_extracted,
    )
