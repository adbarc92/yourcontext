"""Stage 3b split-ownership synthesis, alias normalization, and conflict resolution."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from yourcontext.config import LlmConfig, load_config
from yourcontext.db import StateDB
from yourcontext.llm import LlmClientError, LocalLlmClient, chunk_text
from yourcontext.models import (
    Claim,
    ContextFrontmatter,
    ContextKind,
    ExportTarget,
    ManagedBy,
    parse_frontmatter_doc,
    render_frontmatter_doc,
    slugify,
    yaml_safe_load,
)
from yourcontext.security import validate_loopback_url
from yourcontext.vault import resolve_vault_paths

YOURCONTEXT_BEGIN = "<!-- yourcontext:begin -->"
YOURCONTEXT_END = "<!-- yourcontext:end -->"

_SYNTH_SYSTEM_PROMPT = (
    "You synthesize personal context claims into concise, clean Markdown bullet points. "
    "Preserve EVERY [[WikiLink]] entity and EVERY <!-- conflict: C-... --> marker verbatim. "
    "Do not invent facts not present in the provided claims. Output Markdown bullets only."
)
SYNTH_PROMPT_VERSION = (
    "syn_" + hashlib.sha256(_SYNTH_SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:10]
)

_NEGATION_RE = re.compile(
    r"\b(never|avoid|don't|do not|stop|no longer|forbid|not)\b", re.IGNORECASE
)
_NORM_KEY_RE = re.compile(r"[^a-z0-9]+")
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_WIKILINK_SPLIT_RE = re.compile(r"(\[\[[^\]]+\]\])")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9.+#-]{1,}")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "all",
        "use",
        "using",
        "used",
        "always",
        "never",
        "prefer",
        "preferred",
        "avoid",
        "should",
        "must",
        "keep",
        "only",
        "not",
        "don",
        "instead",
        "into",
        "over",
        "more",
        "less",
        "very",
        "when",
        "where",
        "every",
        "each",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "will",
        "would",
        "can",
        "could",
        "projects",
        "project",
        "responses",
        "replies",
        "work",
        "mode",
        "file",
        "files",
    }
)


class DirtyContextError(RuntimeError):
    """Raised when `20_context/` has uncommitted Git changes and `--allow-dirty` is not set."""


@dataclass(frozen=True)
class SynthesizeSummary:
    """Metrics returned by `run_synthesize`."""

    claims_total: int
    claims_included: int
    claims_low_confidence: int
    claims_rejected: int
    claims_superseded: int
    unresolved_conflicts: int
    files_updated: int
    alias_suggestions: int


@dataclass(frozen=True)
class _ConflictCluster:
    conflict_id: str
    subject: str
    kind: str
    claims: list[Claim]


@dataclass(frozen=True)
class _ResolvedItem:
    statement: str
    entities: list[str]
    claim_ids: list[str]
    conflict_tag: str | None = None
    valid_from: str | None = None
    subject: str = ""
    kind: str = ""


def _check_git_clean(vault_root: Path) -> None:
    if not (vault_root / ".git").exists():
        return
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", "20_context"],
            cwd=vault_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DirtyContextError(
            "Git executable not found to verify clean `20_context/`; install git or pass "
            "--allow-dirty."
        ) from exc
    if proc.returncode != 0:
        raise DirtyContextError(
            f"Unable to verify clean Git state for `20_context/` (exit {proc.returncode}): "
            f"{proc.stderr.strip() or 'git status failed'}. Pass --allow-dirty to override."
        )
    if proc.stdout.strip():
        raise DirtyContextError(
            "20_context/ has uncommitted Git changes. "
            "Commit/stash them first or pass --allow-dirty."
        )


def _load_aliases(aliases_path: Path) -> tuple[dict[str, str], set[str]]:
    """Return `(lowercase_alias -> Canonical, set_of_canonical_lower)`."""
    alias_map: dict[str, str] = {}
    explicit_canonicals: set[str] = set()
    if not aliases_path.is_file():
        return alias_map, explicit_canonicals
    raw = yaml_safe_load(aliases_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return alias_map, explicit_canonicals
    entities = raw.get("entities")
    if not isinstance(entities, dict):
        return alias_map, explicit_canonicals
    for canonical, aliases in entities.items():
        if not isinstance(canonical, str) or not canonical.strip():
            continue
        canon = canonical.strip()
        explicit_canonicals.add(canon.lower())
        alias_map[canon.lower()] = canon
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    alias_map[alias.strip().lower()] = canon
    return alias_map, explicit_canonicals


@dataclass(frozen=True)
class _Resolutions:
    conflicts: dict[str, dict[str, Any]]
    rejected_ids: set[str]
    promoted_ids: set[str]


def _extract_id_list(raw_list: Any) -> set[str]:
    result: set[str] = set()
    if not isinstance(raw_list, list):
        return result
    for item in raw_list:
        if isinstance(item, str) and item.strip():
            result.add(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
            result.add(item["id"].strip())
    return result


def _load_resolutions(resolutions_path: Path) -> _Resolutions:
    if not resolutions_path.is_file():
        return _Resolutions(conflicts={}, rejected_ids=set(), promoted_ids=set())
    raw = yaml_safe_load(resolutions_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return _Resolutions(conflicts={}, rejected_ids=set(), promoted_ids=set())
    raw_conflicts = raw.get("conflicts")
    conflicts: dict[str, dict[str, Any]] = {}
    if isinstance(raw_conflicts, dict):
        for cid, entry in raw_conflicts.items():
            if isinstance(cid, str) and isinstance(entry, dict):
                conflicts[cid.strip()] = entry
    return _Resolutions(
        conflicts=conflicts,
        rejected_ids=_extract_id_list(raw.get("rejected_claims")),
        promoted_ids=_extract_id_list(raw.get("promoted_claims")),
    )


_VALID_SUBJECT_KINDS: frozenset[str] = frozenset(
    {"profile", "preferences", "project", "topic", "entity", "general"}
)
_VALID_CLAIM_KINDS: frozenset[str] = frozenset(
    {
        "preference",
        "profile",
        "rule",
        "project_fact",
        "decision",
        "entity_fact",
        "topic_note",
        "workflow",
    }
)


def _fast_parse_claim(line: str) -> Claim | None:
    """Parse a `claims.jsonl` line via `json.loads` with fallback to `Claim.model_validate`."""
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None

    cid = obj.get("id")
    doc_id = obj.get("doc_id")
    chunk_idx = obj.get("chunk_idx")
    source_archive = obj.get("source_archive")
    subject = obj.get("subject")
    subject_kind = obj.get("subject_kind")
    kind = obj.get("kind")
    statement = obj.get("statement")
    entities = obj.get("entities", [])
    confidence = obj.get("confidence")
    valid_from = obj.get("valid_from", None)
    replaces_previous = obj.get("replaces_previous", False)
    evidence_quote = obj.get("evidence_quote", "")
    extracted_at = obj.get("extracted_at")
    model_id = obj.get("model_id")
    prompt_version = obj.get("prompt_version")

    if (
        isinstance(cid, str)
        and isinstance(doc_id, str)
        and isinstance(chunk_idx, int)
        and not isinstance(chunk_idx, bool)
        and chunk_idx >= 0
        and isinstance(source_archive, str)
        and isinstance(subject, str)
        and isinstance(subject_kind, str)
        and subject_kind in _VALID_SUBJECT_KINDS
        and isinstance(kind, str)
        and kind in _VALID_CLAIM_KINDS
        and isinstance(statement, str)
        and isinstance(entities, list)
        and all(isinstance(e, str) for e in entities)
        and isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and 0.0 <= float(confidence) <= 1.0
        and (valid_from is None or isinstance(valid_from, str))
        and isinstance(replaces_previous, bool)
        and isinstance(evidence_quote, str)
        and isinstance(extracted_at, str)
        and isinstance(model_id, str)
        and isinstance(prompt_version, str)
    ):
        return Claim.model_construct(
            id=cid,
            doc_id=doc_id,
            chunk_idx=chunk_idx,
            source_archive=source_archive,
            subject=subject,
            subject_kind=cast(Any, subject_kind),
            kind=cast(Any, kind),
            statement=statement,
            entities=entities,
            confidence=float(confidence),
            valid_from=valid_from,
            replaces_previous=replaces_previous,
            evidence_quote=evidence_quote,
            extracted_at=extracted_at,
            model_id=model_id,
            prompt_version=prompt_version,
        )
    try:
        return Claim.model_validate(obj)
    except ValueError:
        return None


def _load_claims(claims_path: Path) -> list[Claim]:
    """Load and deduplicate claims by `claim.id` (last occurrence wins)."""
    if not claims_path.is_file():
        return []
    deduped: dict[str, Claim] = {}
    # Iterate lines directly; str.splitlines() would also split on U+2028/U+2029.
    with claims_path.open(encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            c = _fast_parse_claim(stripped)
            if c is not None:
                deduped[c.id] = c
    return [deduped[cid] for cid in sorted(deduped.keys())]


def _canonicalize(name: str, alias_map: dict[str, str]) -> str:
    cleaned = name.strip()
    return alias_map.get(cleaned.lower(), cleaned)


def _norm_entity_bucket(name: str) -> str:
    key = _NORM_KEY_RE.sub("", name.lower())
    if len(key) > 3 and key.endswith("s"):
        key = key[:-1]
    return key


def _find_alias_suggestions(
    raw_names: set[str],
    alias_map: dict[str, str],
) -> list[tuple[str, list[str]]]:
    groups: dict[str, set[str]] = defaultdict(set)
    for name in raw_names:
        cleaned = name.strip()
        if not cleaned or cleaned.lower() in alias_map:
            continue
        bkey = _norm_entity_bucket(cleaned)
        if bkey:
            groups[bkey].add(cleaned)
    suggestions: list[tuple[str, list[str]]] = []
    for variants in groups.values():
        if len(variants) >= 2:
            ordered = sorted(variants, key=lambda v: (not v[0].isupper(), len(v), v))
            suggestions.append((ordered[0], ordered[1:]))
    suggestions.sort(key=lambda pair: pair[0].lower())
    return suggestions


def _valid_iso_date(val: str | None) -> str | None:
    if isinstance(val, str):
        cleaned = val.strip()[:10]
        if _ISO_DATE_RE.match(cleaned):
            try:
                datetime.strptime(cleaned, "%Y-%m-%d")
                return cleaned
            except ValueError:
                return None
    return None


def _content_tokens(claim: Claim) -> set[str]:
    raw_tokens = set(_TOKEN_RE.findall(claim.statement.lower()))
    return {t for t in raw_tokens if len(t) >= 3 and t not in _STOPWORDS}


def _has_topical_overlap(a: Claim, b: Claim) -> bool:
    """Require real topical overlap so unrelated rules/preferences never collide."""
    ents_a = {e.lower() for e in a.entities if e.strip()}
    ents_b = {e.lower() for e in b.entities if e.strip()}
    if ents_a & ents_b:
        return True
    toks_a = _content_tokens(a)
    toks_b = _content_tokens(b)
    shared = toks_a & toks_b
    if len(shared) >= 2:
        return True
    # Allow 1 shared specific topic token when at least one statement is very short
    return len(shared) == 1 and min(len(toks_a), len(toks_b)) <= 3


def _statements_conflict(a: Claim, b: Claim) -> bool:
    norm_a = " ".join(a.statement.lower().split())
    norm_b = " ".join(b.statement.lower().split())
    if norm_a == norm_b:
        return False
    if not _has_topical_overlap(a, b):
        return False
    if a.replaces_previous or b.replaces_previous:
        return True
    if a.kind not in {"preference", "rule", "decision"}:
        return False
    neg_a = bool(_NEGATION_RE.search(norm_a))
    neg_b = bool(_NEGATION_RE.search(norm_b))
    return neg_a != neg_b


_CONFLICT_KINDS: frozenset[str] = frozenset({"preference", "rule", "decision"})


class _ClaimPairIndex:
    """Per-group precomputed claim features + inverted index over entities/content tokens.

    `_has_topical_overlap` is False for any pair sharing no lowercase entity and no content
    token, so only pairs co-occurring in a posting list can ever supersede or conflict.
    Candidates are returned in ascending group order to preserve deterministic iteration.
    """

    __slots__ = ("_ents", "_toks", "_norms", "_negs", "_features", "_posting")

    def __init__(self, claims: Sequence[Claim]) -> None:
        self._ents = [frozenset(e.lower() for e in c.entities if e.strip()) for c in claims]
        self._toks = [frozenset(_content_tokens(c)) for c in claims]
        self._norms = [" ".join(c.statement.lower().split()) for c in claims]
        self._negs = [bool(_NEGATION_RE.search(norm)) for norm in self._norms]
        self._features: list[list[tuple[str, str]]] = []
        self._posting: dict[tuple[str, str], list[int]] = defaultdict(list)
        for idx, (ents, toks) in enumerate(zip(self._ents, self._toks, strict=True)):
            feats = [("e", e) for e in ents]
            feats.extend(("t", t) for t in toks)
            self._features.append(feats)
            for feat in feats:
                self._posting[feat].append(idx)

    def candidates(self, idx: int) -> list[int]:
        """Return sorted group indices sharing at least one entity/token with *idx*."""
        found: set[int] = set()
        for feat in self._features[idx]:
            found.update(self._posting[feat])
        return sorted(found)

    def topical_overlap(self, i: int, j: int) -> bool:
        """Precomputed equivalent of `_has_topical_overlap(claims[i], claims[j])`."""
        if self._ents[i] & self._ents[j]:
            return True
        toks_a = self._toks[i]
        toks_b = self._toks[j]
        shared = toks_a & toks_b
        if len(shared) >= 2:
            return True
        return len(shared) == 1 and min(len(toks_a), len(toks_b)) <= 3

    def statements_conflict(self, a: Claim, i: int, b: Claim, j: int) -> bool:
        """Precomputed equivalent of `_statements_conflict(a, b)`."""
        if self._norms[i] == self._norms[j]:
            return False
        if not self.topical_overlap(i, j):
            return False
        if a.replaces_previous or b.replaces_previous:
            return True
        if a.kind not in _CONFLICT_KINDS:
            return False
        return self._negs[i] != self._negs[j]


def _conflict_id_for_claims(claims: list[Claim]) -> str:
    key = "|".join(sorted(c.id for c in claims))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:6].upper()
    return f"C-{digest}"


@lru_cache(maxsize=4096)
def _compile_entity_pattern(clean: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(clean)}(?!\w)", re.IGNORECASE)


def _format_wikilink_statement(statement: str, entities: list[str]) -> str:
    """Link canonical entities as `[[Entity]]` without nesting or breaking symbols like `C++`."""
    result = statement.strip()
    if not entities:
        return result
    unlinked: list[str] = []
    seen: set[str] = set()
    # Link longer entity names first so "Project Alpha" links before "Alpha"
    ordered_entities = sorted(
        (e.strip() for e in entities if e.strip()),
        key=len,
        reverse=True,
    )
    for clean in ordered_entities:
        clean_lower = clean.lower()
        if clean_lower in seen:
            continue
        seen.add(clean_lower)
        if f"[[{clean}]]" in result:
            continue

        pattern = _compile_entity_pattern(clean)
        wikilink = f"[[{clean}]]"

        def _replace_with_wikilink(_m: re.Match[str], link: str = wikilink) -> str:
            return link

        if "[[" not in result:
            new_result, count = pattern.subn(_replace_with_wikilink, result, count=1)
            if count:
                result = new_result
            else:
                unlinked.append(wikilink)
            continue

        replaced = False
        segments = _WIKILINK_SPLIT_RE.split(result)
        for idx, seg in enumerate(segments):
            if seg.startswith("[[") and seg.endswith("]]"):
                continue
            if not replaced and pattern.search(seg):
                segments[idx] = pattern.sub(_replace_with_wikilink, seg, count=1)
                replaced = True
        if replaced:
            result = "".join(segments)
        else:
            unlinked.append(wikilink)

    if unlinked:
        result = f"{result} ({', '.join(unlinked)})"
    return result


def _render_deterministic_block(items: list[_ResolvedItem]) -> str:
    if not items:
        return "_No active claims._"
    lines: list[str] = []
    for item in items:
        stmt = _format_wikilink_statement(item.statement, item.entities)
        suffix = f" <!-- conflict: {item.conflict_tag} -->" if item.conflict_tag else ""
        date_tag = f" _(since {item.valid_from})_" if item.valid_from else ""
        lines.append(f"- {stmt}{date_tag}{suffix}")
    return "\n".join(lines)


def _sanitize_llm_markdown(raw: str) -> str:
    cleaned = _THINK_RE.sub("", raw).strip()
    cleaned = cleaned.replace(YOURCONTEXT_BEGIN, "").replace(YOURCONTEXT_END, "").strip()
    return cleaned


def _render_llm_block(
    client: LocalLlmClient,
    title: str,
    items: list[_ResolvedItem],
) -> str:
    fallback = _render_deterministic_block(items)
    if not items:
        return fallback

    max_input_tokens = max(
        512, client.config.max_context_tokens - client.config.output_reserve_tokens - 1024
    )
    chunks = chunk_text(fallback, max_chunk_tokens=max_input_tokens, overlap_tokens=0)
    rendered_parts: list[str] = []
    for chunk in chunks:
        user_prompt = (
            f"Context section: {title}\n"
            f"Synthesize these verified items into concise Markdown bullets:\n\n{chunk}"
        )
        try:
            raw = client.complete_text(_SYNTH_SYSTEM_PROMPT, user_prompt, temperature=0.0)
            cleaned = _sanitize_llm_markdown(raw)
            if not cleaned:
                return fallback
            rendered_parts.append(cleaned)
        except LlmClientError:
            return fallback

    combined = "\n".join(rendered_parts)
    # Guarantee every required conflict marker survives LLM synthesis
    for item in items:
        if item.conflict_tag:
            marker = f"<!-- conflict: {item.conflict_tag} -->"
            if marker not in combined:
                rendered_item = _format_wikilink_statement(item.statement, item.entities)
                combined += f"\n- {rendered_item} {marker}"
    return combined


def _merge_split_ownership_file(
    target_path: Path,
    *,
    doc_id: str,
    kind: ContextKind,
    default_priority: int,
    title: str,
    summary: str,
    machine_block: str,
    claim_count: int,
    now_iso: str,
) -> bool:
    """Update a `managed_by: mixed` or new context file while preserving all human text.

    Returns False if skipped because `managed_by == "human"`.
    """
    safe_block = machine_block.replace(YOURCONTEXT_BEGIN, "").replace(YOURCONTEXT_END, "").strip()
    fenced = f"{YOURCONTEXT_BEGIN}\n{safe_block}\n{YOURCONTEXT_END}"

    if target_path.is_file():
        existing_text = target_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter_doc(existing_text)
        if str(meta.get("managed_by", "mixed")).lower() == "human":
            return False

        raw_priority = meta.get("priority", default_priority)
        priority = (
            raw_priority
            if (
                isinstance(raw_priority, int)
                and not isinstance(raw_priority, bool)
                and 1 <= raw_priority <= 5
            )
            else default_priority
        )
        raw_targets = meta.get("export_targets")
        if isinstance(raw_targets, list):
            # Preserve an explicit human opt-out (`export_targets: []`)
            valid_targets: list[ExportTarget] = [
                cast(ExportTarget, t)
                for t in raw_targets
                if isinstance(t, str) and t in {"claude", "agents", "bundle", "capsule"}
            ]
        else:
            valid_targets = ["claude", "agents", "bundle"]

        managed_raw = str(meta.get("managed_by", "mixed")).lower()
        managed_by: ManagedBy = (
            cast(ManagedBy, managed_raw)
            if managed_raw in {"machine", "mixed", "human"}
            else "mixed"
        )

        fm = ContextFrontmatter(
            id=str(meta.get("id") or doc_id),
            kind=kind,
            managed_by=managed_by,
            priority=priority,
            export_targets=valid_targets,
            summary=str(meta.get("summary") or summary),
            updated_at=now_iso,
            source_claim_count=claim_count,
        )

        begin_idx = body.find(YOURCONTEXT_BEGIN)
        end_idx = (
            body.find(YOURCONTEXT_END, begin_idx + len(YOURCONTEXT_BEGIN))
            if begin_idx != -1
            else -1
        )
        if begin_idx != -1 and end_idx != -1:
            new_body = body[:begin_idx] + fenced + body[end_idx + len(YOURCONTEXT_END) :]
        else:
            stripped_body = body.rstrip("\n")
            new_body = f"{stripped_body}\n\n{fenced}\n" if stripped_body else f"{fenced}\n"
    else:
        fm = ContextFrontmatter(
            id=doc_id,
            kind=kind,
            managed_by="mixed",
            priority=default_priority,
            export_targets=["claude", "agents", "bundle"],
            summary=summary,
            updated_at=now_iso,
            source_claim_count=claim_count,
        )
        new_body = f"# {title}\n\n{fenced}\n"

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(
        render_frontmatter_doc(fm.model_dump(mode="python"), new_body),
        encoding="utf-8",
    )
    return True


def _clear_stale_managed_files(
    context_dir: Path,
    active_relpaths: set[str],
    now_iso: str,
) -> int:
    """Clear stale `<!-- yourcontext:begin/end -->` blocks when all claims are removed."""
    cleared = 0
    if not context_dir.is_dir():
        return 0
    for md_path in sorted(context_dir.rglob("*.md")):
        rel = md_path.relative_to(context_dir).as_posix()
        if rel.startswith("manual/") or rel in active_relpaths:
            continue
        raw = md_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter_doc(raw)
        if str(meta.get("managed_by", "mixed")).lower() == "human":
            continue
        begin_idx = body.find(YOURCONTEXT_BEGIN)
        end_idx = (
            body.find(YOURCONTEXT_END, begin_idx + len(YOURCONTEXT_BEGIN))
            if begin_idx != -1
            else -1
        )
        if begin_idx == -1 or end_idx == -1:
            continue
        existing_block = body[begin_idx + len(YOURCONTEXT_BEGIN) : end_idx].strip()
        if existing_block == "_No active claims._" and meta.get("source_claim_count") == 0:
            continue
        kind_raw = str(meta.get("kind", "general"))
        ckind: ContextKind = (
            cast(ContextKind, kind_raw)
            if kind_raw in {"profile", "preferences", "project", "topic", "entity", "general"}
            else "general"
        )
        updated = _merge_split_ownership_file(
            md_path,
            doc_id=str(meta.get("id") or f"ctx_{slugify(md_path.stem)}"),
            kind=ckind,
            default_priority=3,
            title=md_path.stem,
            summary=str(meta.get("summary") or md_path.stem),
            machine_block="_No active claims._",
            claim_count=0,
            now_iso=now_iso,
        )
        if updated:
            cleared += 1
    return cleared


def _write_review_reports(
    review_dir: Path,
    *,
    all_claims: list[Claim],
    disposition: dict[str, str],
    low_conf_claims: list[Claim],
    unresolved_clusters: list[_ConflictCluster],
    alias_suggestions: list[tuple[str, list[str]]],
) -> None:
    review_dir.mkdir(parents=True, exist_ok=True)

    disp_lines = [
        "# Synthesis Claim Disposition",
        "",
        (
            f"> Exhaustive accounting of all **{len(all_claims)}** claims in "
            "`.yourcontext/claims.jsonl`."
        ),
        "",
        "| Claim ID | Subject | Kind | Confidence | Disposition |",
        "|---|---|---|---:|---|",
    ]
    for c in sorted(all_claims, key=lambda x: x.id):
        disp = disposition.get(c.id, "unassigned")
        safe_subj = c.subject.replace("|", "\\|")
        disp_lines.append(
            f"| `{c.id}` | {safe_subj} | `{c.kind}` | {c.confidence:.2f} | `{disp}` |"
        )
    disp_lines.append("")
    (review_dir / "disposition.md").write_text("\n".join(disp_lines), encoding="utf-8")

    conf_lines = ["# Unresolved Context Conflicts", ""]
    if not unresolved_clusters:
        conf_lines.append("_No unresolved conflicts._")
    else:
        conf_lines.append(
            "> Resolve any item below by adding its ID under `conflicts:` in "
            "`20_context/resolutions.yaml` and re-running `yourcontext synthesize`."
        )
        conf_lines.append("")
        for cl in unresolved_clusters:
            conf_lines.append(f"## {cl.conflict_id}")
            conf_lines.append(f"- **Subject:** {cl.subject} (`{cl.kind}`)")
            for c in cl.claims:
                date_str = c.valid_from or "undated"
                conf_lines.append(
                    f"- `{c.id}` ({date_str}, conf={c.confidence:.2f}, `{c.source_archive}`): "
                    f"{c.statement}"
                )
                if c.evidence_quote:
                    conf_lines.append(f"  > {c.evidence_quote}")
            conf_lines.append("")
    conf_lines.append("")
    (review_dir / "conflicts.md").write_text("\n".join(conf_lines), encoding="utf-8")

    low_lines = ["# Low-Confidence Claims", ""]
    if not low_conf_claims:
        low_lines.append("_No low-confidence claims._")
    else:
        low_lines.append(
            "> Promote any valid claim by adding its ID to `promoted_claims:` in "
            "`20_context/resolutions.yaml`."
        )
        low_lines.extend(
            ["", "| Claim ID | Subject | Confidence | Statement |", "|---|---|---:|---|"]
        )
        for c in sorted(low_conf_claims, key=lambda x: (-x.confidence, x.id)):
            stmt = c.statement.replace("|", "\\|")
            low_lines.append(f"| `{c.id}` | {c.subject} | {c.confidence:.2f} | {stmt} |")
    low_lines.append("")
    (review_dir / "low-confidence.md").write_text("\n".join(low_lines), encoding="utf-8")

    alias_lines = ["# Suggested Entity Aliases", ""]
    if not alias_suggestions:
        alias_lines.append("_No new entity alias suggestions._")
    else:
        alias_lines.append(
            "> Copy desired entries into `20_context/aliases.yaml` under `entities:`."
        )
        alias_lines.append("")
        alias_lines.append("```yaml")
        for canon, variants in alias_suggestions:
            alias_lines.append(f"  {canon}:")
            for v in variants:
                alias_lines.append(f"    - {v}")
        alias_lines.append("```")
    alias_lines.append("")
    (review_dir / "alias-suggestions.md").write_text("\n".join(alias_lines), encoding="utf-8")


def run_synthesize(
    vault_dir: Path,
    *,
    allow_dirty: bool = False,
    use_llm: bool = True,
    base_url: str | None = None,
    model: str | None = None,
) -> SynthesizeSummary:
    """Run Stage 3b split-ownership synthesis into `20_context/` and `90_review/`."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
        )
    if not allow_dirty:
        _check_git_clean(paths.root)

    vault_cfg = load_config(paths.config_path)
    pipeline_cfg = vault_cfg.pipeline
    alias_map, explicit_canonicals = _load_aliases(paths.aliases_path)
    resolutions = _load_resolutions(paths.resolutions_path)
    all_claims = _load_claims(paths.claims_path)

    raw_entity_names: set[str] = set()
    for c in all_claims:
        raw_entity_names.add(c.subject)
        raw_entity_names.update(c.entities)
    alias_suggestions = _find_alias_suggestions(raw_entity_names, alias_map)

    disposition: dict[str, str] = {}
    low_conf_claims: list[Claim] = []
    active_claims: list[Claim] = []
    rejected_count = 0

    for c in all_claims:
        if c.id in resolutions.rejected_ids:
            disposition[c.id] = "rejected_by_human"
            rejected_count += 1
            continue
        if c.confidence < pipeline_cfg.min_confidence and c.id not in resolutions.promoted_ids:
            disposition[c.id] = "low_confidence"
            low_conf_claims.append(c)
            continue
        canon_subj = _canonicalize(c.subject, alias_map)
        canon_ents = list(dict.fromkeys(_canonicalize(e, alias_map) for e in c.entities))
        active_claims.append(
            c.model_copy(
                update={
                    "subject": canon_subj,
                    "entities": canon_ents,
                    "valid_from": _valid_iso_date(c.valid_from),
                }
            )
        )

    groups: dict[tuple[str, str], list[Claim]] = defaultdict(list)
    for c in active_claims:
        groups[(c.subject.lower(), c.kind)].append(c)

    superseded_count = 0
    unresolved_clusters: list[_ConflictCluster] = []
    # Keyed case-insensitively by (subject_kind, subject_lower); track canonical display label
    accepted_by_subject: dict[tuple[str, str], list[_ResolvedItem]] = defaultdict(list)
    subject_display_name: dict[tuple[str, str], str] = {}
    claim_resolution_note: dict[str, str] = {}

    for (_subj_lower, kind), group in sorted(groups.items()):
        # 1. Unambiguous temporal superseding (requires strict ISO dates + topical overlap!)
        # Singleton groups have no pairs; larger groups only inspect feature-sharing pairs.
        pair_index = _ClaimPairIndex(group) if len(group) > 1 else None
        superseded_ids: set[str] = set()
        if pair_index is not None:
            for newer_idx, newer in enumerate(group):
                if not newer.replaces_previous or not newer.valid_from:
                    continue
                for older_idx in pair_index.candidates(newer_idx):
                    older = group[older_idx]
                    if older.id == newer.id or older.id in superseded_ids:
                        continue
                    if (
                        older.valid_from
                        and older.valid_from < newer.valid_from
                        and pair_index.topical_overlap(newer_idx, older_idx)
                    ):
                        superseded_ids.add(older.id)
                        disposition[older.id] = f"superseded_by:{newer.id}"
                        superseded_count += 1

        remaining_positions = [
            pos for pos, c in enumerate(group) if c.id not in superseded_ids
        ]
        if not remaining_positions:
            continue

        # 2. Direct (non-transitive) conflict clustering with topical overlap guard
        visited: set[str] = set()
        for base_pos in remaining_positions:
            base = group[base_pos]
            if base.id in visited:
                continue
            cluster = [base]
            visited.add(base.id)
            if pair_index is not None:
                for other_pos in pair_index.candidates(base_pos):
                    if other_pos <= base_pos:
                        continue
                    other = group[other_pos]
                    if other.id in superseded_ids or other.id in visited:
                        continue
                    if pair_index.statements_conflict(base, base_pos, other, other_pos):
                        cluster.append(other)
                        visited.add(other.id)

            subj_key = (base.subject_kind, base.subject.lower())
            if subj_key not in subject_display_name or base.subject[0].isupper():
                subject_display_name[subj_key] = base.subject

            if len(cluster) == 1:
                accepted_by_subject[subj_key].append(
                    _ResolvedItem(
                        statement=base.statement,
                        entities=base.entities,
                        claim_ids=[base.id],
                        valid_from=base.valid_from,
                        subject=base.subject,
                        kind=kind,
                    )
                )
                continue

            conflict_id = _conflict_id_for_claims(cluster)
            res_entry = resolutions.conflicts.get(conflict_id)
            if res_entry is not None and str(res_entry.get("status", "")).lower() == "resolved":
                override = res_entry.get("override_statement")
                if isinstance(override, str) and override.strip():
                    ents = list(dict.fromkeys(e for m in cluster for e in m.entities))
                    accepted_by_subject[subj_key].append(
                        _ResolvedItem(
                            statement=override.strip(),
                            entities=ents,
                            claim_ids=[m.id for m in cluster],
                            subject=base.subject,
                            kind=kind,
                        )
                    )
                    for m in cluster:
                        claim_resolution_note[m.id] = f"resolved_by_human:{conflict_id}"
                else:
                    raw_winners = res_entry.get("winner_claim_ids")
                    winner_set = (
                        {str(w).strip() for w in raw_winners if isinstance(w, str)}
                        if isinstance(raw_winners, list)
                        else set()
                    )
                    for m in cluster:
                        if m.id in winner_set:
                            accepted_by_subject[subj_key].append(
                                _ResolvedItem(
                                    statement=m.statement,
                                    entities=m.entities,
                                    claim_ids=[m.id],
                                    valid_from=m.valid_from,
                                    subject=m.subject,
                                    kind=kind,
                                )
                            )
                            claim_resolution_note[m.id] = f"resolved:{conflict_id}"
                        else:
                            disposition[m.id] = f"resolved_by_human:{conflict_id}"
            else:
                ranked = sorted(
                    cluster,
                    key=lambda x: (x.confidence, x.valid_from or "", x.id),
                    reverse=True,
                )
                primary = ranked[0]
                unresolved_clusters.append(
                    _ConflictCluster(
                        conflict_id=conflict_id,
                        subject=base.subject,
                        kind=kind,
                        claims=ranked,
                    )
                )
                accepted_by_subject[subj_key].append(
                    _ResolvedItem(
                        statement=primary.statement,
                        entities=primary.entities,
                        claim_ids=[primary.id],
                        conflict_tag=conflict_id,
                        valid_from=primary.valid_from,
                        subject=primary.subject,
                        kind=kind,
                    )
                )
                claim_resolution_note[primary.id] = f"conflict:{conflict_id}"
                for loser in ranked[1:]:
                    disposition[loser.id] = f"conflict:{conflict_id}"

    target_buckets: dict[str, tuple[str, ContextKind, int, str, list[_ResolvedItem]]] = {}

    def _add_to_target(
        rel: str,
        doc_id: str,
        ckind: ContextKind,
        priority: int,
        title: str,
        items: list[_ResolvedItem],
    ) -> None:
        if rel not in target_buckets:
            target_buckets[rel] = (doc_id, ckind, priority, title, [])
        target_buckets[rel][4].extend(items)

    subject_claim_counts: dict[tuple[str, str], int] = {
        k: sum(len(it.claim_ids) for it in items) for k, items in accepted_by_subject.items()
    }

    for (skind, subj_lower), items in sorted(accepted_by_subject.items()):
        subj = subject_display_name.get((skind, subj_lower), subj_lower)
        if skind == "profile":
            _add_to_target("profile.md", "ctx_profile", "profile", 2, "Profile", items)
        elif skind == "preferences":
            _add_to_target(
                "preferences.md", "ctx_preferences", "preferences", 1, "Preferences", items
            )
        elif skind in {"project", "topic", "entity"}:
            meets_threshold = (
                subject_claim_counts[(skind, subj_lower)]
                >= pipeline_cfg.min_claims_for_dedicated_file
                or subj_lower in explicit_canonicals
            )
            if meets_threshold:
                folder = {"project": "projects", "topic": "topics", "entity": "entities"}[skind]
                prio = {"project": 2, "topic": 3, "entity": 4}[skind]
                slug = slugify(subj)
                _add_to_target(
                    f"{folder}/{slug}.md",
                    f"ctx_{skind}_{slug}",
                    cast(ContextKind, skind),
                    prio,
                    subj,
                    items,
                )
            else:
                _add_to_target("general.md", "ctx_general", "general", 4, "General Context", items)
        else:
            _add_to_target("general.md", "ctx_general", "general", 4, "General Context", items)

    llm_client: LocalLlmClient | None = None
    model_id = "deterministic"
    if use_llm and target_buckets:
        resolved_url = validate_loopback_url(base_url or vault_cfg.llm.base_url)
        llm_cfg = LlmConfig(
            base_url=resolved_url,
            model=model or vault_cfg.llm.model,
            max_context_tokens=vault_cfg.llm.max_context_tokens,
            output_reserve_tokens=vault_cfg.llm.output_reserve_tokens,
            timeout_seconds=vault_cfg.llm.timeout_seconds,
        )
        llm_client = LocalLlmClient(llm_cfg)
        model_id = llm_client.resolve_model()

    state_db = StateDB(paths.state_db_path)
    files_updated = 0
    claims_included = 0
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    try:
        state_db.init_schema()
        syn_run_id = state_db.start_synthesis_run(
            model_id=model_id, prompt_version=SYNTH_PROMPT_VERSION
        )

        for rel, (doc_id, ckind, priority, title, items) in sorted(target_buckets.items()):
            block = (
                _render_llm_block(llm_client, title, items)
                if llm_client is not None
                else _render_deterministic_block(items)
            )
            summary_line = (
                items[0].statement[:120] if items else f"Synthesized context for {title}."
            )
            unique_cids = list(dict.fromkeys(cid for it in items for cid in it.claim_ids))
            updated = _merge_split_ownership_file(
                paths.context_dir / rel,
                doc_id=doc_id,
                kind=ckind,
                default_priority=priority,
                title=title,
                summary=summary_line,
                machine_block=block,
                claim_count=len(unique_cids),
                now_iso=now_iso,
            )
            if updated:
                files_updated += 1
            for cid in unique_cids:
                if cid not in disposition:
                    if not updated:
                        disposition[cid] = f"skipped_human_owned:20_context/{rel}"
                    else:
                        note = claim_resolution_note.get(cid)
                        disposition[cid] = (
                            f"included:20_context/{rel} ({note})"
                            if note
                            else f"included:20_context/{rel}"
                        )
                        claims_included += 1

        files_updated += _clear_stale_managed_files(
            paths.context_dir, set(target_buckets.keys()), now_iso
        )

        _write_review_reports(
            paths.review_dir,
            all_claims=all_claims,
            disposition=disposition,
            low_conf_claims=low_conf_claims,
            unresolved_clusters=unresolved_clusters,
            alias_suggestions=alias_suggestions,
        )
        state_db.finish_synthesis_run(
            syn_run_id,
            claims_processed=len(all_claims),
            conflicts_count=len(unresolved_clusters),
        )
    finally:
        if llm_client is not None:
            llm_client.close()
        state_db.close()

    return SynthesizeSummary(
        claims_total=len(all_claims),
        claims_included=claims_included,
        claims_low_confidence=len(low_conf_claims),
        claims_rejected=rejected_count,
        claims_superseded=superseded_count,
        unresolved_conflicts=len(unresolved_clusters),
        files_updated=files_updated,
        alias_suggestions=len(alias_suggestions),
    )
