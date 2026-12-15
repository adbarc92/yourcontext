"""Dual private/share-safe Markdown renderer, share-safe manifest builder, and atomic writer."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from yourcontext.query.sanitize import RedactionCounts, sanitize_text
from yourcontext.query.scanner import ScanResult
from yourcontext.query.scoring import MatchedClaim, MatchedDoc, QueryMatchSet
from yourcontext.query.spec import QueryPrivacy, QuerySpec

_DOC_HANDLE_RE = re.compile(r"\[DOC-\d+\]")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}")

_SYNTHESIS_HEADING = "## Local LLM Synthesis\n\n"
_SYNTHESIS_TRIM_MARKER = "\n\n[... synthesis trimmed to share-safe budget ...]"
_EXCERPT_TRIM_MARKER = "\n\n[... excerpt trimmed to share-safe budget ...]"
_SYNTHESIS_BUDGET_SHARE = 0.35
_MIN_TRIMMED_EXCERPT_BODY_BYTES = 64


@dataclass(frozen=True)
class RenderedQueryOutputs:
    """File paths and summary metrics returned by `render_and_write_outputs`."""

    out_dir: Path
    private_md_path: Path
    share_safe_md_path: Path
    manifest_json_path: Path
    share_safe_bytes: int
    docs_in_share_safe: int
    docs_omitted_budget: int
    claims_in_share_safe: int
    claims_omitted_budget: int
    redaction_counts: RedactionCounts


@dataclass(frozen=True)
class _PreparedDoc:
    mdoc: MatchedDoc
    source_label: str
    date_label: str | None
    header: str
    excerpts: list[str]


@dataclass(frozen=True)
class _PreparedClaim:
    mclaim: MatchedClaim
    date_label: str | None
    block: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_prefix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _close_open_fence(text: str) -> str:
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if fence_char:
            close_m = _FENCE_CLOSE_RE.match(line)
            if close_m is not None:
                closing = close_m.group(1)
                if closing[0] == fence_char and len(closing) >= fence_len:
                    fence_char = ""
                    fence_len = 0
            continue
        open_m = _FENCE_OPEN_RE.match(line)
        if open_m is not None:
            fence, info = open_m.group(1), open_m.group(2)
            if not (fence[0] == "`" and "`" in info):
                fence_char, fence_len = fence[0], len(fence)
    if fence_char:
        return f"{text}\n{fence_char * fence_len}"
    return text


def _slice_on_clean_boundary(text: str, max_bytes: int) -> str:
    raw = _truncate_utf8_prefix(text, max_bytes)
    if not raw:
        return ""
    if len(raw) < len(text) and text[len(raw)] == "\n":
        stripped = raw.rstrip()
        if stripped:
            return stripped

    min_para_pos = len(raw) // 2
    para_pos = raw.rfind("\n\n")
    if para_pos >= min_para_pos:
        sliced = raw[:para_pos].rstrip()
        if sliced:
            return sliced

    line_pos = raw.rfind("\n")
    if line_pos > 0:
        sliced = raw[:line_pos].rstrip()
        if sliced:
            return sliced

    space_pos = raw.rfind(" ")
    if space_pos >= len(raw) // 2:
        sliced = raw[:space_pos].rstrip()
        if sliced:
            return sliced

    return raw.rstrip()


def _trim_body_to_utf8_bytes(text: str, max_bytes: int, trim_marker: str) -> str:
    if max_bytes <= 0:
        return ""
    if _utf8_len(text) <= max_bytes:
        return text

    marker_bytes = _utf8_len(trim_marker)
    if max_bytes <= marker_bytes:
        return _truncate_utf8_prefix(text, max_bytes).rstrip()

    target_bytes = max_bytes - marker_bytes
    for _ in range(3):
        sliced = _slice_on_clean_boundary(text, target_bytes)
        if not sliced:
            break
        closed = _close_open_fence(sliced)
        candidate = f"{closed}{trim_marker}"
        candidate_bytes = _utf8_len(candidate)
        if candidate_bytes <= max_bytes:
            return candidate
        target_bytes -= candidate_bytes - max_bytes

    fallback = _truncate_utf8_prefix(text, max_bytes - marker_bytes).rstrip()
    if fallback:
        return f"{fallback}{trim_marker}"
    return _truncate_utf8_prefix(trim_marker.lstrip(), max_bytes)


def _format_date_by_grain(
    timestamp: str,
    grain: Literal["day", "month", "none"],
) -> str | None:
    if grain == "none":
        return None
    cleaned = timestamp.strip()
    if not cleaned:
        return None
    if grain == "day":
        return cleaned[:10] if _ISO_DAY_RE.match(cleaned) else None
    return cleaned[:7] if _ISO_MONTH_RE.match(cleaned) else None


def _sanitize_model_id(raw_model: str | None, privacy: QueryPrivacy) -> str | None:
    if raw_model is None:
        return None
    candidate = raw_model.strip()
    if not candidate:
        return None
    if "\\" in candidate:
        basename = PureWindowsPath(candidate).name
        candidate = basename if basename else "[REDACTED_PATH]"
    elif "/" in candidate:
        basename = PurePosixPath(candidate).name
        candidate = basename if basename else "[REDACTED_PATH]"
    scrubbed, _ = sanitize_text(candidate, privacy)
    return scrubbed.strip() or None


def _format_redaction_summary(counts: RedactionCounts) -> str:
    return (
        f"Redacted: {counts.paths} paths, {counts.emails} emails, "
        f"{counts.phones} phones, {counts.secrets} secrets, "
        f"{counts.url_queries} url_queries, {counts.usernames} usernames, "
        f"{counts.extra_terms} extra_terms"
    )


def _format_overflow_notice(docs_omitted: int, claims_omitted: int) -> str:
    parts: list[str] = []
    if docs_omitted > 0:
        parts.append(f"_{docs_omitted} additional matched document(s) omitted due to byte budget._")
    if claims_omitted > 0:
        parts.append(f"_{claims_omitted} additional matched claim(s) omitted due to byte budget._")
    return "\n\n".join(parts)


def _render_private_markdown(
    *,
    match_set: QueryMatchSet,
    scan: ScanResult,
    spec: QuerySpec,
    run_at: str,
    synthesis_markdown: str | None,
    local_llm_model: str | None,
) -> str:
    clean_synth = synthesis_markdown.strip() if synthesis_markdown else ""
    llm_status = (
        f"enabled ({local_llm_model or 'unknown'})" if clean_synth else "disabled"
    )
    lines: list[str] = [
        f"# Vault Query (Private): {spec.slug}",
        "",
        f"- **Run at:** `{run_at}`",
        f"- **Intent:** {spec.intent or '(none)'}",
        (
            f"- **Vault scanned:** {scan.docs_scanned} docs · {scan.units_scanned} units "
            f"· {scan.claims_scanned} claims · "
            f"{scan.logical_dupes_collapsed} logical dupes collapsed"
        ),
        (
            f"- **Matched:** {len(match_set.matched_docs)} docs · "
            f"{len(match_set.matched_claims)} claims · "
            f"{match_set.duplicates_collapsed} near-duplicates collapsed"
        ),
        f"- **Local LLM:** {llm_status}",
    ]

    if clean_synth:
        lines.extend(["", "## Local LLM Synthesis", "", clean_synth])

    lines.extend(["", "## Matched Documents"])
    if not match_set.matched_docs:
        lines.extend(["", "_No matching documents found._"])
    else:
        for mdoc in match_set.matched_docs:
            doc = mdoc.doc
            terms_str = ", ".join(mdoc.matched_terms) if mdoc.matched_terms else "(none)"
            lines.extend(
                [
                    "",
                    f"### {mdoc.handle} {doc.title}",
                    "",
                    f"- **Relpath:** `{doc.relpath}`",
                    (
                        f"- **Layer / Subdir / Tier:** {doc.layer} / "
                        f"{doc.source_subdir or '(root)'} / Tier {doc.signal_tier}"
                    ),
                    (
                        f"- **Timestamps:** created `{doc.created_at or 'unknown'}` · "
                        f"updated `{doc.updated_at or 'unknown'}`"
                    ),
                    f"- **Score:** {mdoc.best_score:.2f}",
                    f"- **Matched terms:** {terms_str}",
                ]
            )
            for ex_idx, ex in enumerate(mdoc.excerpts, start=1):
                trim_note = " (trimmed)" if ex.trimmed else ""
                ex_hdr = f"<!-- excerpt {ex_idx}: score {ex.score:.2f}{trim_note} -->"
                lines.extend(["", ex_hdr, ex.text])

    if match_set.matched_claims:
        lines.extend(["", "## Extracted Claims"])
        for mc in match_set.matched_claims:
            claim = mc.claim
            terms_str = ", ".join(mc.matched_terms) if mc.matched_terms else "(none)"
            lines.extend(
                [
                    "",
                    f"### {mc.handle} {claim.subject} ({claim.kind})",
                    "",
                    f"- **Confidence:** {claim.confidence:.2f} · **Score:** {mc.score:.2f}",
                    f"- **Timestamp:** `{claim.timestamp or 'unknown'}`",
                    f"- **Source archive:** `{claim.source_archive}`",
                    f"- **Matched terms:** {terms_str}",
                    f"- **Statement:** {claim.statement}",
                ]
            )
            if claim.evidence_quote:
                lines.append(f"- **Evidence quote:** {claim.evidence_quote}")

    return "\n".join(lines).rstrip() + "\n"


def _prepare_docs_and_claims(
    match_set: QueryMatchSet,
    spec: QuerySpec,
) -> tuple[list[_PreparedDoc], list[_PreparedClaim], RedactionCounts]:
    total_counts = RedactionCounts()
    prepared_docs: list[_PreparedDoc] = []
    grain = spec.privacy.keep_dates_grain

    for mdoc in match_set.matched_docs:
        doc = mdoc.doc
        source_label = doc.source_subdir or doc.layer
        date_label = _format_date_by_grain(doc.updated_at or doc.created_at, grain)
        header_parts = [f"### {mdoc.handle}", source_label]
        if date_label is not None:
            header_parts.append(date_label)
        header_parts.append(f"score {mdoc.best_score:.2f}")
        header = " · ".join(header_parts)

        scrubbed_excerpts: list[str] = []
        for ex in mdoc.excerpts:
            scrubbed, counts = sanitize_text(ex.text, spec.privacy)
            total_counts = total_counts + counts
            scrubbed_excerpts.append(scrubbed)

        prepared_docs.append(
            _PreparedDoc(
                mdoc=mdoc,
                source_label=source_label,
                date_label=date_label,
                header=header,
                excerpts=scrubbed_excerpts,
            )
        )

    prepared_claims: list[_PreparedClaim] = []
    for mc in match_set.matched_claims:
        claim = mc.claim
        date_label = _format_date_by_grain(claim.timestamp, grain)
        header_parts = [f"### {mc.handle}", claim.kind]
        if date_label is not None:
            header_parts.append(date_label)
        header_parts.append(f"score {mc.score:.2f}")
        header = " · ".join(header_parts)

        scrubbed_body, counts = sanitize_text(claim.unit.text, spec.privacy)
        total_counts = total_counts + counts
        prepared_claims.append(
            _PreparedClaim(
                mclaim=mc,
                date_label=date_label,
                block=f"{header}\n\n{scrubbed_body}",
            )
        )

    return (prepared_docs, prepared_claims, total_counts)


def _prioritize_docs(
    prepared_docs: Sequence[_PreparedDoc],
    cited_handles: Sequence[str],
) -> tuple[list[_PreparedDoc], set[str]]:
    by_handle = {p.mdoc.handle: p for p in prepared_docs}
    prioritized: list[_PreparedDoc] = []
    cited_kept_handles: set[str] = set()

    for handle in cited_handles:
        if handle in by_handle and handle not in cited_kept_handles:
            prioritized.append(by_handle[handle])
            cited_kept_handles.add(handle)

    for p in prepared_docs:
        if p.mdoc.handle not in cited_kept_handles:
            prioritized.append(p)

    return (prioritized, cited_kept_handles)


def _fit_single_doc_block(
    pdoc: _PreparedDoc,
    remaining_bytes: int,
    *,
    allow_trim_first_excerpt: bool,
) -> str | None:
    if not pdoc.excerpts:
        return pdoc.header if _utf8_len(pdoc.header) <= remaining_bytes else None

    full_block = "\n\n".join([pdoc.header, *pdoc.excerpts])
    if _utf8_len(full_block) <= remaining_bytes:
        return full_block

    if len(pdoc.excerpts) > 1:
        for count in range(len(pdoc.excerpts) - 1, 0, -1):
            omitted_ex = len(pdoc.excerpts) - count
            note = f"_[... {omitted_ex} additional excerpt(s) omitted due to byte budget ...]_"
            candidate = "\n\n".join([pdoc.header, *pdoc.excerpts[:count], note])
            if _utf8_len(candidate) <= remaining_bytes:
                return candidate

    if not allow_trim_first_excerpt:
        return None

    prefix = f"{pdoc.header}\n\n"
    avail_for_excerpt = remaining_bytes - _utf8_len(prefix)
    if avail_for_excerpt < _MIN_TRIMMED_EXCERPT_BODY_BYTES + _utf8_len(_EXCERPT_TRIM_MARKER):
        return None

    trimmed_excerpt = _trim_body_to_utf8_bytes(
        pdoc.excerpts[0], avail_for_excerpt, _EXCERPT_TRIM_MARKER
    )
    if not trimmed_excerpt:
        return None
    candidate = f"{prefix}{trimmed_excerpt}"
    return candidate if _utf8_len(candidate) <= remaining_bytes else None


def _render_share_safe_markdown(
    *,
    match_set: QueryMatchSet,
    scan: ScanResult,
    spec: QuerySpec,
    synthesis_markdown: str | None,
) -> tuple[str, int, int, int, int, RedactionCounts, list[_PreparedDoc], list[_PreparedClaim]]:
    max_bytes = spec.privacy.max_share_safe_bytes
    prepared_docs, prepared_claims, total_redactions = _prepare_docs_and_claims(match_set, spec)

    scrubbed_intent = ""
    if spec.intent:
        scrubbed_intent, intent_counts = sanitize_text(spec.intent, spec.privacy)
        total_redactions = total_redactions + intent_counts

    clean_synth = synthesis_markdown.strip() if synthesis_markdown else ""
    synth_section = ""
    cited_handles: list[str] = []
    if clean_synth:
        scrubbed_synth, synth_counts = sanitize_text(clean_synth, spec.privacy)
        total_redactions = total_redactions + synth_counts
        synth_cap = int(max_bytes * _SYNTHESIS_BUDGET_SHARE)
        body_cap = synth_cap - _utf8_len(_SYNTHESIS_HEADING)
        if body_cap > 0:
            capped_body = _trim_body_to_utf8_bytes(
                scrubbed_synth, body_cap, _SYNTHESIS_TRIM_MARKER
            )
            if capped_body:
                synth_section = f"{_SYNTHESIS_HEADING}{capped_body}"
                cited_handles = list(dict.fromkeys(_DOC_HANDLE_RE.findall(capped_body)))

    redaction_line = _format_redaction_summary(total_redactions)
    header_lines = [
        f"# Vault Query (Share-Safe): {spec.slug}",
        "",
        f"- **Intent:** {scrubbed_intent or '(none)'}",
        (
            f"- **Scanned:** {scan.docs_scanned} docs · {scan.units_scanned} units "
            f"· {scan.claims_scanned} claims"
        ),
        (
            f"- **Matched:** {len(match_set.matched_docs)} docs · "
            f"{len(match_set.matched_claims)} claims · "
            f"{match_set.duplicates_collapsed} duplicates collapsed"
        ),
        f"- **{redaction_line}**",
    ]
    preamble = "\n".join(header_lines)
    if synth_section:
        preamble = f"{preamble}\n\n{synth_section}"

    total_docs = len(prepared_docs)
    total_claims = len(prepared_claims)
    worst_overflow = _format_overflow_notice(total_docs, total_claims)
    overflow_reserve = _utf8_len(f"\n\n{worst_overflow}") if worst_overflow else 0
    budget_limit = max_bytes - overflow_reserve

    prioritized_docs, cited_handles_set = _prioritize_docs(prepared_docs, cited_handles)
    used_bytes = _utf8_len(preamble)
    kept_doc_blocks: list[str] = []
    empty_docs_section: str | None = None

    if prioritized_docs and used_bytes < budget_limit:
        first_doc_prefix_bytes = _utf8_len("\n\n## Matched Documents\n\n")
        for pdoc in prioritized_docs:
            prefix_bytes = first_doc_prefix_bytes if not kept_doc_blocks else 2
            remaining = budget_limit - used_bytes - prefix_bytes
            if remaining <= 0:
                break
            allow_trim = (not kept_doc_blocks) or (pdoc.mdoc.handle in cited_handles_set)
            block = _fit_single_doc_block(
                pdoc,
                remaining,
                allow_trim_first_excerpt=allow_trim,
            )
            if block is None:
                break
            kept_doc_blocks.append(block)
            used_bytes += prefix_bytes + _utf8_len(block)
    elif total_docs == 0:
        candidate_empty = "## Matched Documents\n\n_No matching documents found._"
        empty_cost = 2 + _utf8_len(candidate_empty)
        if used_bytes + empty_cost <= budget_limit:
            empty_docs_section = candidate_empty
            used_bytes += empty_cost

    kept_claim_blocks: list[str] = []
    if prepared_claims and used_bytes < budget_limit:
        first_claim_prefix_bytes = _utf8_len("\n\n## Extracted Claims\n\n")
        for pclaim in prepared_claims:
            prefix_bytes = first_claim_prefix_bytes if not kept_claim_blocks else 2
            remaining = budget_limit - used_bytes - prefix_bytes
            if _utf8_len(pclaim.block) <= remaining:
                kept_claim_blocks.append(pclaim.block)
                used_bytes += prefix_bytes + _utf8_len(pclaim.block)
            else:
                break

    docs_in_share_safe = len(kept_doc_blocks)
    docs_omitted_budget = total_docs - docs_in_share_safe
    claims_in_share_safe = len(kept_claim_blocks)
    claims_omitted_budget = total_claims - claims_in_share_safe

    sections: list[str] = [preamble]
    if kept_doc_blocks:
        sections.append("## Matched Documents\n\n" + "\n\n".join(kept_doc_blocks))
    elif empty_docs_section is not None:
        sections.append(empty_docs_section)

    if kept_claim_blocks:
        sections.append("## Extracted Claims\n\n" + "\n\n".join(kept_claim_blocks))

    overflow_notice = _format_overflow_notice(docs_omitted_budget, claims_omitted_budget)
    if overflow_notice:
        sections.append(overflow_notice)

    rendered = "\n\n".join(sections)

    if _utf8_len(rendered) > max_bytes:
        docs_in_share_safe = 0
        docs_omitted_budget = total_docs
        claims_in_share_safe = 0
        claims_omitted_budget = total_claims
        overflow_notice = _format_overflow_notice(docs_omitted_budget, claims_omitted_budget)
        compact_parts = [f"# {spec.slug}", redaction_line]
        if overflow_notice:
            compact_parts.append(overflow_notice)
        rendered = "\n\n".join(compact_parts)
        if _utf8_len(rendered) > max_bytes:
            rendered = _truncate_utf8_prefix(rendered, max_bytes)

    rendered_bytes = _utf8_len(rendered)
    if rendered_bytes > max_bytes:
        raise RuntimeError(
            f"Rendered share-safe output ({rendered_bytes} bytes) exceeded "
            f"max_share_safe_bytes ({max_bytes})."
        )
    return (
        rendered,
        docs_in_share_safe,
        docs_omitted_budget,
        claims_in_share_safe,
        claims_omitted_budget,
        total_redactions,
        prepared_docs,
        prepared_claims,
    )


def _build_manifest_payload(
    *,
    match_set: QueryMatchSet,
    scan: ScanResult,
    spec: QuerySpec,
    run_at: str,
    docs_in_share_safe: int,
    docs_omitted_budget: int,
    claims_in_share_safe: int,
    claims_omitted_budget: int,
    local_llm_used: bool,
    local_llm_model: str | None,
    redaction_counts: RedactionCounts,
    prepared_docs: Sequence[_PreparedDoc],
    prepared_claims: Sequence[_PreparedClaim],
) -> dict[str, Any]:
    documents = [
        {
            "handle": pdoc.mdoc.handle,
            "layer": pdoc.mdoc.doc.layer,
            "source_subdir": pdoc.mdoc.doc.source_subdir,
            "date": pdoc.date_label,
            "score": round(pdoc.mdoc.best_score, 4),
            "matched_terms": list(pdoc.mdoc.matched_terms),
            "excerpt_count": len(pdoc.mdoc.excerpts),
        }
        for pdoc in prepared_docs
    ]
    claims = [
        {
            "handle": pclaim.mclaim.handle,
            "kind": pclaim.mclaim.claim.kind,
            "date": pclaim.date_label,
            "score": round(pclaim.mclaim.score, 4),
            "matched_terms": list(pclaim.mclaim.matched_terms),
        }
        for pclaim in prepared_claims
    ]
    return {
        "slug": spec.slug,
        "run_at": run_at,
        "docs_scanned": scan.docs_scanned,
        "units_scanned": scan.units_scanned,
        "claims_scanned": scan.claims_scanned,
        "docs_matched": len(match_set.matched_docs),
        "claims_matched": len(match_set.matched_claims),
        "duplicates_collapsed": match_set.duplicates_collapsed,
        "docs_in_share_safe": docs_in_share_safe,
        "docs_omitted_budget": docs_omitted_budget,
        "claims_in_share_safe": claims_in_share_safe,
        "claims_omitted_budget": claims_omitted_budget,
        "local_llm_used": local_llm_used,
        "local_llm_model": local_llm_model,
        "redaction_counts": redaction_counts.as_dict(),
        "documents": documents,
        "claims": claims,
    }


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    try:
        # Write UTF-8 bytes directly so Windows CRLF translation cannot inflate share-safe size.
        tmp.write_bytes(content.encode("utf-8"))
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def render_and_write_outputs(
    match_set: QueryMatchSet,
    scan: ScanResult,
    spec: QuerySpec,
    out_dir: Path,
    *,
    synthesis_markdown: str | None = None,
    local_llm_model: str | None = None,
) -> RenderedQueryOutputs:
    """Render private, share-safe, and manifest outputs and write them atomically."""
    run_at = _utc_now_iso()
    local_llm_used = bool(synthesis_markdown and synthesis_markdown.strip())
    resolved_model = local_llm_model if local_llm_used else None
    share_safe_model = _sanitize_model_id(resolved_model, spec.privacy)

    private_md = _render_private_markdown(
        match_set=match_set,
        scan=scan,
        spec=spec,
        run_at=run_at,
        synthesis_markdown=synthesis_markdown,
        local_llm_model=resolved_model,
    )

    (
        share_safe_md,
        docs_in_share_safe,
        docs_omitted_budget,
        claims_in_share_safe,
        claims_omitted_budget,
        redaction_counts,
        prepared_docs,
        prepared_claims,
    ) = _render_share_safe_markdown(
        match_set=match_set,
        scan=scan,
        spec=spec,
        synthesis_markdown=synthesis_markdown,
    )

    manifest_payload = _build_manifest_payload(
        match_set=match_set,
        scan=scan,
        spec=spec,
        run_at=run_at,
        docs_in_share_safe=docs_in_share_safe,
        docs_omitted_budget=docs_omitted_budget,
        claims_in_share_safe=claims_in_share_safe,
        claims_omitted_budget=claims_omitted_budget,
        local_llm_used=local_llm_used,
        local_llm_model=share_safe_model,
        redaction_counts=redaction_counts,
        prepared_docs=prepared_docs,
        prepared_claims=prepared_claims,
    )
    manifest_json = json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n"

    private_md_path = out_dir / f"{spec.slug}.private.md"
    share_safe_md_path = out_dir / f"{spec.slug}.share-safe.md"
    manifest_json_path = out_dir / f"{spec.slug}.manifest.json"

    _write_text_atomic(private_md_path, private_md)
    _write_text_atomic(share_safe_md_path, share_safe_md)
    _write_text_atomic(manifest_json_path, manifest_json)

    return RenderedQueryOutputs(
        out_dir=out_dir,
        private_md_path=private_md_path,
        share_safe_md_path=share_safe_md_path,
        manifest_json_path=manifest_json_path,
        share_safe_bytes=_utf8_len(share_safe_md),
        docs_in_share_safe=docs_in_share_safe,
        docs_omitted_budget=docs_omitted_budget,
        claims_in_share_safe=claims_in_share_safe,
        claims_omitted_budget=claims_omitted_budget,
        redaction_counts=redaction_counts,
    )
