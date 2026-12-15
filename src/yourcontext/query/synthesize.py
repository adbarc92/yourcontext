"""Loopback-only local LLM synthesizer for surgical vault query matches."""

from __future__ import annotations

import re

from yourcontext.config import LlmConfig
from yourcontext.llm import LlmClientError, LocalLlmClient, chunk_text
from yourcontext.query.sanitize import sanitize_text
from yourcontext.query.scoring import MatchedDoc, MatchedExcerpt, QueryMatchSet
from yourcontext.query.spec import QuerySpec
from yourcontext.security import validate_loopback_url

_THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_MAX_REDUCE_ROUNDS = 3

_SYNTHESIS_SYSTEM_PROMPT = (
    "You synthesize pre-sanitized excerpts and claims from a private local vault. "
    "Only report facts directly present in the provided context. "
    "Always cite supporting [DOC-###] and [CLAIM-###] handles verbatim. "
    "Never invent file paths, personal details, or unsupported claims. Output clean Markdown."
)

_MAP_SYSTEM_PROMPT = (
    "You extract structured findings from one chunk of pre-sanitized vault excerpts. "
    "Return concise Markdown bullets preserving every relevant fact and citing [DOC-###] "
    "and [CLAIM-###] handles verbatim. Do not invent facts or omit citations."
)


def _strip_thinking(raw_text: str) -> str:
    return _THINK_RE.sub("", raw_text).strip()


def _collect_sanitized_blocks(match_set: QueryMatchSet, spec: QuerySpec) -> list[str]:
    candidates: list[tuple[float, int, int, MatchedDoc, MatchedExcerpt]] = []
    for doc_idx, mdoc in enumerate(match_set.matched_docs):
        for ex_idx, ex in enumerate(mdoc.excerpts):
            candidates.append((ex.score, doc_idx, ex_idx, mdoc, ex))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    selected = candidates[: spec.synthesis.max_input_excerpts]

    blocks: list[str] = []
    for _score, _doc_idx, _ex_idx, mdoc, ex in selected:
        scrubbed_excerpt, _ = sanitize_text(ex.text, spec.privacy)
        if not scrubbed_excerpt.strip():
            continue
        source_label = mdoc.doc.source_subdir or mdoc.doc.layer
        blocks.append(f"{mdoc.handle} ({source_label}, score {ex.score:.2f})\n{scrubbed_excerpt}")

    for mc in match_set.matched_claims:
        scrubbed_subj, _ = sanitize_text(mc.claim.subject, spec.privacy)
        scrubbed_stmt, _ = sanitize_text(mc.claim.statement, spec.privacy)
        if not scrubbed_stmt.strip():
            continue
        blocks.append(f"{mc.handle} ({mc.claim.kind}: {scrubbed_subj})\n{scrubbed_stmt}")

    return blocks


def synthesize_matches(
    match_set: QueryMatchSet,
    spec: QuerySpec,
    llm_config: LlmConfig,
) -> tuple[str, str]:
    """Synthesize pre-sanitized query matches through a loopback local LLM.

    Returns `(synthesis_markdown, resolved_model_id)`.
    """
    validated_url = validate_loopback_url(llm_config.base_url)
    safe_config = LlmConfig(
        base_url=validated_url,
        model=llm_config.model,
        max_context_tokens=llm_config.max_context_tokens,
        output_reserve_tokens=llm_config.output_reserve_tokens,
        timeout_seconds=llm_config.timeout_seconds,
    )

    if not match_set.matched_docs and not match_set.matched_claims:
        return ("_No matching excerpts found to synthesize._", safe_config.model)

    blocks = _collect_sanitized_blocks(match_set, spec)
    if not blocks:
        return ("_No matching excerpts found to synthesize._", safe_config.model)

    prompt_budget = max(
        256,
        safe_config.max_context_tokens - safe_config.output_reserve_tokens - 512,
    )
    chunks = chunk_text("\n\n".join(blocks), max_chunk_tokens=prompt_budget, overlap_tokens=0)
    if not chunks:
        return ("_No matching excerpts found to synthesize._", safe_config.model)

    scrubbed_intent = ""
    if spec.intent:
        scrubbed_intent, _ = sanitize_text(spec.intent, spec.privacy)
    intent_line = f"Query intent: {scrubbed_intent}\n" if scrubbed_intent else ""
    focus = spec.synthesis.prompt_focus

    with LocalLlmClient(safe_config) as client:
        resolved_model_id = client.resolve_model()
        if len(chunks) == 1:
            user_prompt = (
                f"{intent_line}"
                f"Task focus: {focus}\n\n"
                f"Source excerpts and claims:\n\n{chunks[0]}"
            )
            raw_final = client.complete_text(_SYNTHESIS_SYSTEM_PROMPT, user_prompt)
        else:
            extracted_parts: list[str] = []
            total_chunks = len(chunks)
            for idx, chunk in enumerate(chunks, start=1):
                map_prompt = (
                    f"{intent_line}"
                    f"Target focus: {focus}\n"
                    f"Chunk {idx}/{total_chunks} — extract concise structured items "
                    "citing [DOC-###] and [CLAIM-###] handles:\n\n"
                    f"{chunk}"
                )
                mapped = _strip_thinking(client.complete_text(_MAP_SYSTEM_PROMPT, map_prompt))
                if mapped:
                    extracted_parts.append(mapped)

            if not extracted_parts:
                raise LlmClientError(
                    "Local LLM returned empty intermediate synthesis across all chunks."
                )

            merged_items = "\n\n".join(extracted_parts)
            reduce_chunks = chunk_text(
                merged_items,
                max_chunk_tokens=prompt_budget,
                overlap_tokens=0,
            )
            for reduce_round in range(1, _MAX_REDUCE_ROUNDS + 1):
                if len(reduce_chunks) <= 1:
                    break
                next_parts: list[str] = []
                total_rc = len(reduce_chunks)
                for rc_idx, rc in enumerate(reduce_chunks, start=1):
                    round_prompt = (
                        f"{intent_line}"
                        f"Target focus: {focus}\n"
                        f"Merge round {reduce_round}, batch {rc_idx}/{total_rc} — "
                        "consolidate and deduplicate these extracted items while preserving "
                        "accurate [DOC-###] and [CLAIM-###] citations:\n\n"
                        f"{rc}"
                    )
                    reduced = _strip_thinking(
                        client.complete_text(_MAP_SYSTEM_PROMPT, round_prompt)
                    )
                    if reduced:
                        next_parts.append(reduced)
                if not next_parts:
                    raise LlmClientError(
                        "Local LLM returned empty intermediate synthesis during reduce."
                    )
                merged_items = "\n\n".join(next_parts)
                reduce_chunks = chunk_text(
                    merged_items,
                    max_chunk_tokens=prompt_budget,
                    overlap_tokens=0,
                )

            if len(reduce_chunks) > 1:
                merged_items = reduce_chunks[0]

            reduce_prompt = (
                f"{intent_line}"
                f"Task focus: {focus}\n\n"
                "Merge and deduplicate the extracted items below into one cohesive Markdown "
                "synthesis, preserving accurate [DOC-###] and [CLAIM-###] citations:\n\n"
                f"{merged_items}"
            )
            raw_final = client.complete_text(_SYNTHESIS_SYSTEM_PROMPT, reduce_prompt)

    cleaned_final = _strip_thinking(raw_final)
    if not cleaned_final:
        raise LlmClientError("Local LLM returned an empty synthesis response.")

    return (cleaned_final, resolved_model_id)
