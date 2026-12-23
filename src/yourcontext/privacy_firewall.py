"""Zero-leak privacy firewall, reversible alias map, and audit logging."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple

from yourcontext.query.sanitize import _is_fence_close, _parse_fence_open, sanitize_text
from yourcontext.query.spec import QueryPrivacy
from yourcontext.vault import resolve_existing_vault_paths

ALIAS_MAP_FILENAME = "alias-map.json"
MCP_AUDIT_FILENAME = "mcp_audit.jsonl"

_CATEGORY_CLEAN_RE = re.compile(r"[^A-Z0-9_]+")
_PSEUDONYM_RE = re.compile(r"^\[([A-Z0-9_]+)-(\d{3,})\]$")
_PROTECTED_TOKEN_BRANCH = r"\[(?:REDACTED_[A-Z0-9_]+|USER)\]"
_TRUNCATION_MARKER = "\n[... truncated to byte budget ...]"


def hash_query(raw: str) -> str:
    """Return a non-reversible 16-char SHA-256 hex prefix for audit logging."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_category(category: str) -> str:
    cleaned = _CATEGORY_CLEAN_RE.sub("_", category.strip().upper()).strip("_")
    return cleaned or "ENTITY"


def _word_boundary_branch(term: str) -> str:
    left = r"\b" if term[0].isalnum() else r"(?<!\w)"
    right = r"\b" if term[-1].isalnum() else r"(?!\w)"
    return f"{left}{re.escape(term)}{right}"


class AliasMap:
    """Local-only mapping between sensitive terms and stable pseudonyms."""

    def __init__(self, entries: Mapping[str, str] | None = None) -> None:
        self._term_to_pseudo: dict[str, str] = {}
        self._lower_to_term: dict[str, str] = {}
        self._pseudo_to_term: dict[str, str] = {}
        self._category_counters: dict[str, int] = {}
        self._forward_pattern: re.Pattern[str] | None = None
        self._reverse_pattern: re.Pattern[str] | None = None

        if entries:
            for term, pseudo in entries.items():
                self._register_pair(term, pseudo)

    def _register_pair(self, term: str, pseudo: str) -> None:
        cleaned_term = term.strip()
        cleaned_pseudo = pseudo.strip()
        if not cleaned_term or not cleaned_pseudo:
            return
        lowered = cleaned_term.lower()
        self._term_to_pseudo[cleaned_term] = cleaned_pseudo
        self._lower_to_term[lowered] = cleaned_term
        self._pseudo_to_term[cleaned_pseudo] = cleaned_term

        match = _PSEUDONYM_RE.match(cleaned_pseudo)
        if match is not None:
            cat = match.group(1)
            num = int(match.group(2))
            if num > self._category_counters.get(cat, 0):
                self._category_counters[cat] = num

        self._forward_pattern = None
        self._reverse_pattern = None

    @property
    def entries(self) -> dict[str, str]:
        """Return a shallow copy of the term -> pseudonym mapping."""
        return dict(self._term_to_pseudo)

    def __len__(self) -> int:
        return len(self._term_to_pseudo)

    @classmethod
    def load(cls, vault_dir: Path) -> AliasMap:
        """Load `<meta_dir>/alias-map.json` if present, else return an empty AliasMap."""
        paths = resolve_existing_vault_paths(vault_dir)
        map_path = paths.meta_dir / ALIAS_MAP_FILENAME
        if not map_path.is_file():
            return cls()

        raw = json.loads(map_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return cls()

        aliases_obj = raw.get("aliases") if "aliases" in raw else raw
        if not isinstance(aliases_obj, dict):
            return cls()

        entries: dict[str, str] = {}
        for k, v in aliases_obj.items():
            if isinstance(k, str) and isinstance(v, str):
                entries[k] = v
        return cls(entries)

    def save(self, vault_dir: Path) -> Path:
        """Persist the alias map to `<meta_dir>/alias-map.json`."""
        paths = resolve_existing_vault_paths(vault_dir)
        paths.meta_dir.mkdir(parents=True, exist_ok=True)
        map_path = paths.meta_dir / ALIAS_MAP_FILENAME
        payload = {
            "version": 1,
            "aliases": dict(sorted(self._term_to_pseudo.items())),
        }
        map_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return map_path

    def add_alias(self, term: str, category: str = "ENTITY") -> str:
        """Register *term* under *category* and return its stable pseudonym."""
        cleaned = term.strip()
        if not cleaned:
            raise ValueError("Alias term must not be empty.")

        lowered = cleaned.lower()
        existing_term = self._lower_to_term.get(lowered)
        if existing_term is not None:
            return self._term_to_pseudo[existing_term]

        norm_cat = _normalize_category(category)
        counter = self._category_counters.get(norm_cat, 0) + 1
        pseudo = f"[{norm_cat}-{counter:03d}]"
        while pseudo in self._pseudo_to_term:
            counter += 1
            pseudo = f"[{norm_cat}-{counter:03d}]"

        self._category_counters[norm_cat] = counter
        self._register_pair(cleaned, pseudo)
        return pseudo

    def _get_forward_pattern(self) -> re.Pattern[str] | None:
        if not self._term_to_pseudo:
            return None
        if self._forward_pattern is None:
            ordered = sorted(self._term_to_pseudo.keys(), key=len, reverse=True)
            branches = [_PROTECTED_TOKEN_BRANCH, *(_word_boundary_branch(term) for term in ordered)]
            self._forward_pattern = re.compile("|".join(branches), re.IGNORECASE)
        return self._forward_pattern

    def _get_reverse_pattern(self) -> re.Pattern[str] | None:
        if not self._pseudo_to_term:
            return None
        if self._reverse_pattern is None:
            ordered = sorted(self._pseudo_to_term.keys(), key=len, reverse=True)
            self._reverse_pattern = re.compile("|".join(re.escape(p) for p in ordered))
        return self._reverse_pattern

    def pseudonymize(self, text: str) -> tuple[str, int]:
        """Replace configured terms with pseudonyms (case-insensitive, longest-match-first)."""
        if not text:
            return ("", 0)
        pattern = self._get_forward_pattern()
        if pattern is None:
            return (text, 0)

        hits = 0

        def _replace(match: re.Match[str]) -> str:
            nonlocal hits
            canonical = self._lower_to_term.get(match.group(0).lower())
            if canonical is None:
                return match.group(0)
            hits += 1
            return self._term_to_pseudo[canonical]

        replaced = pattern.sub(_replace, text)
        return (replaced, hits)

    def rehydrate(self, text: str) -> str:
        """Restore pseudonyms back to original terms for local owner viewing."""
        if not text:
            return ""
        pattern = self._get_reverse_pattern()
        if pattern is None:
            return text
        return pattern.sub(lambda m: self._pseudo_to_term.get(m.group(0), m.group(0)), text)


class FirewallResult(NamedTuple):
    """Result of scrubbing text through `PrivacyFirewall.scrub`."""

    scrubbed_text: str
    bytes_out: int
    redaction_counts: dict[str, int]
    alias_hits: int


def _truncate_utf8_on_line_boundary(text: str, max_bytes: int) -> tuple[str, int]:
    """Enforce a strict UTF-8 byte budget, preferring clean line boundaries."""
    if max_bytes <= 0:
        return ("", 0)

    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return (text, len(encoded))

    marker_size = len(_TRUNCATION_MARKER.encode("utf-8"))
    marker = _TRUNCATION_MARKER if max_bytes > marker_size + 16 else ""
    budget = max_bytes - marker_size if marker else max_bytes

    kept: list[str] = []
    used = 0
    fence: tuple[str, int] | None = None
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        line_bytes = len(line.encode("utf-8"))
        next_fence = fence
        if fence is None:
            next_fence = _parse_fence_open(content)
        elif _is_fence_close(content, *fence):
            next_fence = None

        # The final newline is stripped. Reserve one LF and the exact opening run.
        reserve = 1 + next_fence[1] if next_fence else 0
        if used + line_bytes - (len(line) - len(content)) + reserve > budget:
            break
        kept.append(line)
        used += line_bytes
        fence = next_fence

    if kept:
        body = "".join(kept).rstrip("\r\n")
        if fence:
            body += "\n" + fence[0] * fence[1]
    else:
        # A partial first line can itself form a fence that has no room to close.
        body = encoded[:budget].decode("utf-8", errors="ignore")
        if _parse_fence_open(body.split("\n", 1)[0]):
            body = ""
    out = body + marker
    return (out, len(out.encode("utf-8")))


class PrivacyFirewall:
    """Zero-leak egress scrubber combining `AliasMap`, `sanitize_text`, and byte budgeting."""

    def __init__(
        self,
        alias_map: AliasMap | None = None,
        *,
        extra_redact_terms: Sequence[str] = (),
        extra_usernames: Sequence[str] = (),
        keep_dates_grain: Literal["day", "month", "none"] = "month",
    ) -> None:
        self.alias_map = alias_map if alias_map is not None else AliasMap()
        self._extra_usernames = tuple(extra_usernames)
        self._privacy = QueryPrivacy(
            redact_paths=True,
            scrub_pii=True,
            keep_dates_grain=keep_dates_grain,
            extra_redact_terms=list(extra_redact_terms),
        )

    @classmethod
    def for_vault(
        cls,
        vault_dir: Path,
        *,
        extra_redact_terms: Sequence[str] = (),
        extra_usernames: Sequence[str] = (),
    ) -> PrivacyFirewall:
        """Build a `PrivacyFirewall` initialized with the vault's persisted `AliasMap`."""
        return cls(
            alias_map=AliasMap.load(vault_dir),
            extra_redact_terms=extra_redact_terms,
            extra_usernames=extra_usernames,
        )

    def scrub(self, text: str, *, max_bytes: int = 16384) -> FirewallResult:
        """Pseudonymize aliases, sanitize PII/paths/secrets, and enforce *max_bytes*."""
        if not text:
            return FirewallResult(
                scrubbed_text="",
                bytes_out=0,
                redaction_counts={
                    "paths": 0,
                    "emails": 0,
                    "phones": 0,
                    "secrets": 0,
                    "url_queries": 0,
                    "usernames": 0,
                    "extra_terms": 0,
                },
                alias_hits=0,
            )

        scrubbed, counts = sanitize_text(
            text,
            self._privacy,
            extra_usernames=self._extra_usernames,
        )
        pseudonymized, alias_hits = self.alias_map.pseudonymize(scrubbed)
        truncated, bytes_out = _truncate_utf8_on_line_boundary(pseudonymized, max_bytes)
        return FirewallResult(
            scrubbed_text=truncated,
            bytes_out=bytes_out,
            redaction_counts=counts.as_dict(),
            alias_hits=alias_hits,
        )

    @staticmethod
    def audit_log(
        vault_dir: Path,
        *,
        tool: str,
        query_hash: str,
        bytes_out: int,
        redactions: dict[str, int],
        alias_hits: int,
    ) -> None:
        """Append a compact, PII-free JSONL audit record to `<meta_dir>/mcp_audit.jsonl`."""
        paths = resolve_existing_vault_paths(vault_dir)
        paths.meta_dir.mkdir(parents=True, exist_ok=True)
        audit_path = paths.meta_dir / MCP_AUDIT_FILENAME
        record = {
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "tool": tool,
            "query_hash": query_hash[:16],
            "bytes_out": int(bytes_out),
            "redactions": {k: int(v) for k, v in redactions.items()},
            "alias_hits": int(alias_hits),
        }
        line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
