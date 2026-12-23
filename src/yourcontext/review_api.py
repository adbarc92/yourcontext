"""Read/write helpers behind the visual Review & Resolve screen of `yourcontext ui`.

Reading parses the machine-written review reports in ``90_review/`` and enriches every
claim ID from ``.yourcontext/claims.jsonl``. Writing only ever touches the two human-owned
files ``20_context/resolutions.yaml`` and ``20_context/aliases.yaml``: each change is a
read-modify-write that preserves every other entry (and the file's leading comment
header) and lands atomically via a temp file + ``Path.replace``.
"""

from __future__ import annotations

import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from yourcontext.models import Claim
from yourcontext.vault import VaultPaths, resolve_existing_vault_paths

__all__ = [
    "ReviewError",
    "accept_alias",
    "load_review_state",
    "promote_claim",
    "reject_claim",
    "resolve_conflict",
]

_MAX_ID_CHARS = 200
_MAX_TEXT_CHARS = 4000
_MAX_LIST_ITEMS = 256

_ID_RE = re.compile(r"^[^\s`|]+$")
_CONFLICT_HEAD_RE = re.compile(r"^##\s+(?P<id>\S+)\s*$")
_SUBJECT_RE = re.compile(r"^-\s+\*\*Subject:\*\*\s*(?P<subject>.*?)\s*\(`(?P<kind>[^`]*)`\)\s*$")
_CLAIM_BULLET_RE = re.compile(r"^-\s+`(?P<id>[^`]+)`(?P<rest>.*)$")
_CLAIM_META_RE = re.compile(
    r"^\s*\((?P<date>[^,()]*),\s*conf=(?P<conf>[0-9]*\.?[0-9]+),\s*`(?P<src>[^`]*)`\):\s?"
    r"(?P<stmt>.*)$"
)
_EVIDENCE_RE = re.compile(r"^\s+>\s?(?P<quote>.*)$")
_LOW_ROW_RE = re.compile(r"^\|\s*`(?P<id>[^`]+)`\s*\|(?P<rest>.*)\|\s*$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
_YAML_FENCE_RE = re.compile(r"```ya?ml[^\n]*\n(?P<body>.*?)```", re.DOTALL)

_RESOLUTIONS_HEADER = (
    "# Human-owned conflict resolutions, rejected claims, and promotions.\n"
    "# yourcontext reads this file during synthesis and NEVER overwrites it.\n"
)
_ALIASES_HEADER = "# Human-owned canonical entity names and aliases for [[WikiLinks]]\n"

# Serializes read-modify-write cycles on the human-owned YAML files within this process.
_WRITE_LOCK = threading.RLock()


class ReviewError(ValueError):
    """A review action was refused: bad input, an uninitialized vault, or an unreadable file."""


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _vault_paths(vault_dir: Path) -> VaultPaths:
    paths = resolve_existing_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise ReviewError(
            f"No yourcontext vault found at {paths.root}. Organize your exports first."
        )
    return paths


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    """Load a YAML mapping, treating a missing/empty file as `{}` and refusing anything else."""
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ReviewError(
            f"{path.name} could not be read as YAML, so yourcontext left it untouched. "
            f"Fix it by hand and try again. Details: {exc}"
        ) from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ReviewError(f"{path.name} must contain a YAML mapping at the top level.")
    return raw


def _leading_comment_header(path: Path, default: str) -> str:
    """Return the file's top-of-file `#` comment block so rewrites keep human notes."""
    if not path.is_file():
        return default
    lines: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("#"):
            lines.append(line)
        elif line.strip() or lines:
            break
    return "\n".join(lines) + "\n" if lines else ""


def _write_yaml_atomic(path: Path, data: dict[str, Any], *, default_header: str) -> None:
    header = _leading_comment_header(path, default_header)
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(header + body, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _ensure_mapping(data: dict[str, Any], key: str, *, file_name: str) -> dict[str, Any]:
    value = data.get(key)
    if value is None:
        value = {}
        data[key] = value
    if not isinstance(value, dict):
        raise ReviewError(f"'{key}' in {file_name} must be a mapping; please fix it by hand.")
    return value


def _ensure_list(data: dict[str, Any], key: str, *, file_name: str) -> list[Any]:
    value = data.get(key)
    if value is None:
        value = []
        data[key] = value
    if not isinstance(value, list):
        raise ReviewError(f"'{key}' in {file_name} must be a list; please fix it by hand.")
    return value


def _entry_id(item: Any) -> str | None:
    if isinstance(item, str) and item.strip():
        return item.strip()
    if isinstance(item, dict):
        raw = item.get("id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _id_set(raw: Any) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {cid for cid in (_entry_id(item) for item in raw) if cid}


def _clean_id(value: object, *, what: str) -> str:
    if not isinstance(value, str):
        raise ReviewError(f"The {what} must be text.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _MAX_ID_CHARS or not _ID_RE.match(cleaned):
        raise ReviewError(f"That {what} is not valid.")
    return cleaned


def _clean_text(value: object, *, what: str, max_chars: int = _MAX_TEXT_CHARS) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ReviewError(f"The {what} must be text.")
    # Collapse to one line: synthesis renders these as single Markdown bullets.
    cleaned = " ".join(value.split())
    if "\x00" in cleaned:
        raise ReviewError(f"The {what} contains invalid characters.")
    if len(cleaned) > max_chars:
        raise ReviewError(f"The {what} is too long (max {max_chars} characters).")
    return cleaned


def _safe_float(text: str, default: float = 0.0) -> float:
    try:
        return float(text)
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _load_claims_by_id(claims_path: Path) -> dict[str, Claim]:
    claims: dict[str, Claim] = {}
    if not claims_path.is_file():
        return claims
    with claims_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                claim = Claim.model_validate_json(stripped)
            except ValueError:
                continue
            claims[claim.id] = claim  # last occurrence wins, matching synthesis
    return claims


def _claim_view(
    cid: str,
    claims: dict[str, Claim],
    *,
    statement: str,
    valid_from: str | None,
    confidence: float,
    source_archive: str,
    evidence_quote: str,
) -> dict[str, Any]:
    claim = claims.get(cid)
    if claim is not None:
        return {
            "id": cid,
            "statement": claim.statement,
            "valid_from": claim.valid_from,
            "confidence": float(claim.confidence),
            "source_archive": claim.source_archive,
            "evidence_quote": claim.evidence_quote,
        }
    return {
        "id": cid,
        "statement": statement,
        "valid_from": valid_from,
        "confidence": confidence,
        "source_archive": source_archive,
        "evidence_quote": evidence_quote,
    }


def _parse_conflicts(text: str, claims: dict[str, Claim]) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    # Raw bullet fields for the claim being parsed (evidence may follow on later lines).
    pending: dict[str, Any] | None = None

    def flush_claim() -> None:
        nonlocal pending
        if current is not None and pending is not None:
            current["claims"].append(
                _claim_view(
                    pending["id"],
                    claims,
                    statement=pending["statement"],
                    valid_from=pending["valid_from"],
                    confidence=pending["confidence"],
                    source_archive=pending["source_archive"],
                    evidence_quote=" ".join(pending["evidence"]).strip(),
                )
            )
        pending = None

    for line in text.splitlines():
        head = _CONFLICT_HEAD_RE.match(line)
        if head:
            flush_claim()
            current = {"id": head.group("id"), "subject": "", "kind": "", "claims": []}
            sections.append(current)
            continue
        if current is None:
            continue
        subject = _SUBJECT_RE.match(line)
        if subject:
            flush_claim()
            current["subject"] = subject.group("subject").strip()
            current["kind"] = subject.group("kind").strip()
            continue
        bullet = _CLAIM_BULLET_RE.match(line)
        if bullet:
            flush_claim()
            rest = bullet.group("rest")
            meta = _CLAIM_META_RE.match(rest)
            if meta:
                date = meta.group("date").strip()
                pending = {
                    "id": bullet.group("id").strip(),
                    "statement": meta.group("stmt").strip(),
                    "valid_from": None if not date or date == "undated" else date,
                    "confidence": _safe_float(meta.group("conf")),
                    "source_archive": meta.group("src").strip(),
                    "evidence": [],
                }
            else:
                pending = {
                    "id": bullet.group("id").strip(),
                    "statement": rest.lstrip(" :").strip(),
                    "valid_from": None,
                    "confidence": 0.0,
                    "source_archive": "",
                    "evidence": [],
                }
            continue
        evidence = _EVIDENCE_RE.match(line)
        if evidence and pending is not None:
            pending["evidence"].append(evidence.group("quote").strip())
    flush_claim()
    return [s for s in sections if s["claims"]]


def _parse_low_confidence(text: str, claims: dict[str, Claim]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = _LOW_ROW_RE.match(line.strip())
        if not match:
            continue
        cid = match.group("id").strip()
        if cid in seen:
            continue
        seen.add(cid)
        parts = [p.strip() for p in _UNESCAPED_PIPE_RE.split(match.group("rest"))]
        subject = parts[0] if parts else ""
        confidence = _safe_float(parts[1]) if len(parts) > 1 else 0.0
        statement = "|".join(parts[2:]).replace("\\|", "|").strip() if len(parts) > 2 else ""
        claim = claims.get(cid)
        if claim is not None:
            rows.append(
                {
                    "id": cid,
                    "subject": claim.subject,
                    "confidence": float(claim.confidence),
                    "statement": claim.statement,
                    "source_archive": claim.source_archive,
                    "evidence_quote": claim.evidence_quote,
                }
            )
        else:
            rows.append(
                {
                    "id": cid,
                    "subject": subject.replace("\\|", "|"),
                    "confidence": confidence,
                    "statement": statement,
                    "source_archive": "",
                    "evidence_quote": "",
                }
            )
    return rows


def _parse_alias_lines(body: str) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current is not None:
            groups[current].append(stripped[2:].strip())
        elif stripped.endswith(":"):
            current = stripped[:-1].strip()
            groups.setdefault(current, [])
    return groups


def _parse_alias_suggestions(text: str) -> list[dict[str, Any]]:
    fence = _YAML_FENCE_RE.search(text)
    if fence is None:
        return []
    body = fence.group("body")
    groups: dict[str, list[str]] = {}
    try:
        # BaseLoader keeps every scalar as a plain string (no `yes` -> True surprises).
        raw = yaml.load(body, Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        raw = None
    if isinstance(raw, dict):
        for key, value in raw.items():
            canonical = str(key).strip()
            if isinstance(value, list):
                groups[canonical] = [str(v).strip() for v in value]
            elif isinstance(value, str) and value.strip():
                groups[canonical] = [value.strip()]
            else:
                groups[canonical] = []
    else:
        groups = _parse_alias_lines(body)

    suggestions: list[dict[str, Any]] = []
    for canonical, aliases in groups.items():
        cleaned = list(dict.fromkeys(a for a in aliases if a and a != canonical))
        if canonical and cleaned:
            suggestions.append({"canonical": canonical, "aliases": cleaned})
    return suggestions


def _alias_index(aliases_data: dict[str, Any]) -> dict[str, set[str]]:
    """Map lowercase canonical name -> lowercase set of its accepted aliases."""
    index: dict[str, set[str]] = {}
    entities = aliases_data.get("entities")
    if not isinstance(entities, dict):
        return index
    for canonical, aliases in entities.items():
        if not isinstance(canonical, str):
            continue
        bucket = index.setdefault(canonical.strip().lower(), set())
        if isinstance(aliases, list):
            bucket.update(a.strip().lower() for a in aliases if isinstance(a, str))
    return index


def _resolution_view(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict) or str(entry.get("status", "")).lower() != "resolved":
        return None
    raw_winners = entry.get("winner_claim_ids")
    winners = (
        [str(w).strip() for w in raw_winners if isinstance(w, str) and w.strip()]
        if isinstance(raw_winners, list)
        else []
    )
    raw_override = entry.get("override_statement")
    override = raw_override.strip() if isinstance(raw_override, str) else ""
    note = entry.get("note")
    return {
        "winner_claim_ids": winners,
        "override_statement": override or None,
        "note": note if isinstance(note, str) else "",
    }


def load_review_state(vault_dir: Path) -> dict[str, Any]:
    """Return every open review item (conflicts, uncertain facts, alias ideas) for the UI.

    Items that already have a human decision recorded in the YAML files but have not yet
    been applied by re-running synthesis carry that decision (`resolution`, `decision`,
    `accepted`) so the UI can show them as "decided - pending rebuild".
    """
    paths = _vault_paths(vault_dir)
    claims = _load_claims_by_id(paths.claims_path)
    resolutions = _read_yaml_mapping(paths.resolutions_path)
    aliases_data = _read_yaml_mapping(paths.aliases_path)

    raw_conflicts = resolutions.get("conflicts")
    conflict_entries: dict[str, Any] = raw_conflicts if isinstance(raw_conflicts, dict) else {}
    rejected_ids = _id_set(resolutions.get("rejected_claims"))
    promoted_ids = _id_set(resolutions.get("promoted_claims"))

    conflicts = _parse_conflicts(_read_text(paths.review_dir / "conflicts.md"), claims)
    for conflict in conflicts:
        conflict["resolution"] = _resolution_view(conflict_entries.get(conflict["id"]))

    low_confidence = _parse_low_confidence(
        _read_text(paths.review_dir / "low-confidence.md"), claims
    )
    for row in low_confidence:
        if row["id"] in rejected_ids:
            row["decision"] = "rejected"
        elif row["id"] in promoted_ids:
            row["decision"] = "promoted"
        else:
            row["decision"] = None

    alias_index = _alias_index(aliases_data)
    alias_suggestions = _parse_alias_suggestions(
        _read_text(paths.review_dir / "alias-suggestions.md")
    )
    for suggestion in alias_suggestions:
        known = alias_index.get(str(suggestion["canonical"]).lower())
        suggestion["accepted"] = known is not None and all(
            a.lower() in known for a in suggestion["aliases"]
        )

    resolved_count = sum(
        1 for entry in conflict_entries.values() if _resolution_view(entry) is not None
    )
    open_count = (
        sum(1 for c in conflicts if c["resolution"] is None)
        + sum(1 for r in low_confidence if r["decision"] is None)
        + sum(1 for s in alias_suggestions if not s["accepted"])
    )
    pending_count = (
        sum(1 for c in conflicts if c["resolution"] is not None)
        + sum(1 for r in low_confidence if r["decision"] is not None)
        + sum(1 for s in alias_suggestions if s["accepted"])
    )
    return {
        "vault": str(paths.root),
        "conflicts": conflicts,
        "low_confidence": low_confidence,
        "alias_suggestions": alias_suggestions,
        "resolved_count": resolved_count,
        "rejected_count": len(rejected_ids),
        "promoted_count": len(promoted_ids),
        "open_count": open_count,
        "pending_count": pending_count,
    }


# ---------------------------------------------------------------------------
# Writing (human-owned YAML only)
# ---------------------------------------------------------------------------


def resolve_conflict(
    vault_dir: Path,
    *,
    conflict_id: str,
    winner_claim_ids: list[str] | None = None,
    override_statement: str | None = None,
    note: str = "",
) -> None:
    """Record a human decision for one conflict in `20_context/resolutions.yaml`."""
    cid = _clean_id(conflict_id, what="conflict ID")
    raw_winners: list[Any] = list(winner_claim_ids or [])
    if len(raw_winners) > _MAX_LIST_ITEMS:
        raise ReviewError("Too many claim IDs.")
    winners = list(dict.fromkeys(_clean_id(w, what="claim ID") for w in raw_winners))
    override = _clean_text(override_statement, what="rule")
    clean_note = _clean_text(note, what="note", max_chars=1000)
    if not winners and not override:
        raise ReviewError("Choose which fact to keep, or write your own rule.")

    paths = _vault_paths(vault_dir)
    with _WRITE_LOCK:
        data = _read_yaml_mapping(paths.resolutions_path)
        conflicts = _ensure_mapping(data, "conflicts", file_name=paths.resolutions_path.name)
        _ensure_list(data, "rejected_claims", file_name=paths.resolutions_path.name)
        _ensure_list(data, "promoted_claims", file_name=paths.resolutions_path.name)
        entry: dict[str, Any] = {"status": "resolved"}
        if winners:
            entry["winner_claim_ids"] = winners
        if override:
            entry["override_statement"] = override
        if clean_note:
            entry["note"] = clean_note
        entry["resolved_at"] = _now_iso()
        conflicts[cid] = entry
        _write_yaml_atomic(paths.resolutions_path, data, default_header=_RESOLUTIONS_HEADER)


def _remove_ids(items: list[Any], claim_id: str) -> list[Any]:
    return [item for item in items if _entry_id(item) != claim_id]


def reject_claim(vault_dir: Path, *, claim_id: str, reason: str = "") -> None:
    """Add a claim to `rejected_claims` (idempotent) and drop it from `promoted_claims`."""
    cid = _clean_id(claim_id, what="claim ID")
    clean_reason = _clean_text(reason, what="reason", max_chars=1000)
    paths = _vault_paths(vault_dir)
    file_name = paths.resolutions_path.name
    with _WRITE_LOCK:
        data = _read_yaml_mapping(paths.resolutions_path)
        _ensure_mapping(data, "conflicts", file_name=file_name)
        rejected = _ensure_list(data, "rejected_claims", file_name=file_name)
        promoted = _ensure_list(data, "promoted_claims", file_name=file_name)
        existing = next((i for i, item in enumerate(rejected) if _entry_id(item) == cid), None)
        new_entry: dict[str, Any] = {"id": cid}
        if clean_reason:
            new_entry["reason"] = clean_reason
        if existing is None:
            rejected.append(new_entry)
        elif clean_reason:
            rejected[existing] = new_entry
        data["promoted_claims"] = _remove_ids(promoted, cid)
        _write_yaml_atomic(paths.resolutions_path, data, default_header=_RESOLUTIONS_HEADER)


def promote_claim(vault_dir: Path, *, claim_id: str) -> None:
    """Add a claim to `promoted_claims` (idempotent) and drop it from `rejected_claims`."""
    cid = _clean_id(claim_id, what="claim ID")
    paths = _vault_paths(vault_dir)
    file_name = paths.resolutions_path.name
    with _WRITE_LOCK:
        data = _read_yaml_mapping(paths.resolutions_path)
        _ensure_mapping(data, "conflicts", file_name=file_name)
        rejected = _ensure_list(data, "rejected_claims", file_name=file_name)
        promoted = _ensure_list(data, "promoted_claims", file_name=file_name)
        if all(_entry_id(item) != cid for item in promoted):
            promoted.append({"id": cid})
        data["rejected_claims"] = _remove_ids(rejected, cid)
        _write_yaml_atomic(paths.resolutions_path, data, default_header=_RESOLUTIONS_HEADER)


def accept_alias(vault_dir: Path, *, canonical: str, aliases: list[str]) -> None:
    """Merge `aliases` into `entities[canonical]` of `20_context/aliases.yaml` (idempotent)."""
    canon = _clean_text(canonical, what="name", max_chars=_MAX_ID_CHARS)
    if not canon:
        raise ReviewError("Please choose a valid name to keep.")
    raw_aliases: list[Any] = list(aliases or [])
    if not raw_aliases:
        raise ReviewError("Please choose at least one alias to merge.")
    if len(raw_aliases) > _MAX_LIST_ITEMS:
        raise ReviewError("Too many aliases.")
    new_aliases: list[str] = []
    for alias in raw_aliases:
        cleaned = _clean_text(alias, what="alias", max_chars=_MAX_ID_CHARS)
        if not cleaned:
            raise ReviewError("Each alias must be non-empty text.")
        if cleaned.lower() != canon.lower():
            new_aliases.append(cleaned)
    if not new_aliases:
        raise ReviewError("The aliases must differ from the name you're keeping.")

    paths = _vault_paths(vault_dir)
    with _WRITE_LOCK:
        data = _read_yaml_mapping(paths.aliases_path)
        entities = _ensure_mapping(data, "entities", file_name=paths.aliases_path.name)
        # Reuse an existing canonical key that differs only by case.
        key = canon
        if canon not in entities:
            wanted = canon.lower()
            matches = [k for k in entities if isinstance(k, str) and k.strip().lower() == wanted]
            key = matches[0] if matches else canon
        current = entities.get(key)
        if current is None:
            merged: list[Any] = []
        elif isinstance(current, list):
            merged = list(current)
        elif isinstance(current, str):
            merged = [current]
        else:
            raise ReviewError(
                f"The aliases for '{key}' in {paths.aliases_path.name} must be a list."
            )
        known = {a.strip().lower() for a in merged if isinstance(a, str)}
        for alias in new_aliases:
            if alias.lower() not in known:
                merged.append(alias)
                known.add(alias.lower())
        entities[key] = merged
        _write_yaml_atomic(paths.aliases_path, data, default_header=_ALIASES_HEADER)
