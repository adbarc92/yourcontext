"""Stage 3a checkpointed claim extraction from Tier A/B archive docs into claims.jsonl."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from ctxvault.config import LlmConfig, load_config
from ctxvault.db import ManifestDB, StateDB
from ctxvault.llm import LlmClientError, LocalLlmClient, chunk_text
from ctxvault.models import (
    Claim,
    ClaimKind,
    SignalTier,
    SubjectKind,
    deterministic_claim_id,
    parse_frontmatter_doc,
)
from ctxvault.security import validate_loopback_url
from ctxvault.vault import resolve_vault_paths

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


def _load_existing_claims(claims_path: Path) -> dict[str, Claim]:
    existing: dict[str, Claim] = {}
    if not claims_path.is_file():
        return existing
    for line in claims_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            claim = Claim.model_validate_json(stripped)
            existing[claim.id] = claim
        except ValueError:
            continue
    return existing


def _write_claims(claims_path: Path, claims: dict[str, Claim]) -> None:
    claims_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = claims_path.with_suffix(".jsonl.tmp")
    lines = [
        claims[cid].model_dump_json()
        for cid in sorted(claims.keys())
    ]
    tmp_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    tmp_path.replace(claims_path)


def run_extract(
    vault_dir: Path,
    *,
    tiers: Sequence[SignalTier] = ("A", "B"),
    limit: int | None = None,
    force: bool = False,
    base_url: str | None = None,
    model: str | None = None,
) -> ExtractSummary:
    """Run Stage 3a checkpointed claim extraction against the local loopback LLM server."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `ctxvault init` first."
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

    # Reserve prompt overhead + output tokens so no chunk ever silently overflows context
    max_chunk_tokens = max(512, llm_cfg.max_context_tokens - llm_cfg.output_reserve_tokens - 1024)

    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        manifest_db.init_schema()
        docs = manifest_db.list_archive_docs(tiers=list(tiers))
    finally:
        manifest_db.close()

    if limit is not None:
        docs = docs[: max(0, limit)]

    state_db = StateDB(paths.state_db_path)
    chunks_processed = 0
    chunks_skipped = 0
    chunks_failed = 0
    claims_extracted = 0

    try:
        state_db.init_schema()
        claims_map = _load_existing_claims(paths.claims_path)

        with LocalLlmClient(llm_cfg) as client:
            model_id = client.resolve_model()

            for doc in docs:
                archive_path = paths.archive_dir / doc.archive_relpath
                if not archive_path.is_file():
                    continue
                meta, body = parse_frontmatter_doc(archive_path.read_text(encoding="utf-8"))
                chunks = chunk_text(body, max_chunk_tokens=max_chunk_tokens)
                if not chunks:
                    continue

                raw_valid = str(meta.get("updated_at") or meta.get("created_at") or "")[:10]
                default_valid_from: str | None = raw_valid or None

                for chunk_idx, chunk in enumerate(chunks):
                    if not force:
                        cp = state_db.get_checkpoint(
                            doc.doc_id, chunk_idx, EXTRACT_PROMPT_VERSION, model_id
                        )
                        if cp is not None and cp.status == "done":
                            chunks_skipped += 1
                            continue

                    user_prompt = (
                        f"Document ID: {doc.doc_id}\n"
                        f"Title: {doc.title}\n"
                        f"Source Type: {doc.source_type}\n"
                        f"Updated At: {doc.updated_at}\n"
                        f"Chunk: {chunk_idx + 1}/{len(chunks)}\n\n"
                        f"--- CONTENT ---\n{chunk}"
                    )
                    try:
                        response = client.complete_json(
                            _EXTRACT_SYSTEM_PROMPT,
                            user_prompt,
                            _ExtractionResponse,
                            retries=1,
                        )
                    except LlmClientError as exc:
                        chunks_failed += 1
                        state_db.upsert_checkpoint(
                            doc_id=doc.doc_id,
                            chunk_idx=chunk_idx,
                            prompt_version=EXTRACT_PROMPT_VERSION,
                            model_id=model_id,
                            status="failed",
                            claims_count=0,
                            error_message=str(exc)[:500],
                        )
                        continue

                    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                    chunk_claims_added = 0
                    for draft in response.claims:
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
                            valid_from=draft.valid_from or default_valid_from,
                            replaces_previous=draft.replaces_previous,
                            evidence_quote=draft.evidence_quote.strip(),
                            extracted_at=now_iso,
                            model_id=model_id,
                            prompt_version=EXTRACT_PROMPT_VERSION,
                        )
                        claims_map[claim.id] = claim
                        chunk_claims_added += 1

                    _write_claims(paths.claims_path, claims_map)
                    state_db.upsert_checkpoint(
                        doc_id=doc.doc_id,
                        chunk_idx=chunk_idx,
                        prompt_version=EXTRACT_PROMPT_VERSION,
                        model_id=model_id,
                        status="done",
                        claims_count=chunk_claims_added,
                    )
                    chunks_processed += 1
                    claims_extracted += chunk_claims_added
    finally:
        state_db.close()

    return ExtractSummary(
        model_id=model_id,
        prompt_version=EXTRACT_PROMPT_VERSION,
        docs_selected=len(docs),
        chunks_processed=chunks_processed,
        chunks_skipped=chunks_skipped,
        chunks_failed=chunks_failed,
        claims_extracted=claims_extracted,
    )
