"""Privacy redactor for paths, PII, secrets, URL queries, usernames, and custom terms."""

from __future__ import annotations

import getpass
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from yourcontext.query.spec import QueryPrivacy

_PLACEHOLDER_TOKEN = r"\[(?:REDACTED_(?:PATH|EMAIL|PHONE|SECRET|QUERY|TERM)|USER)\]"
_PLACEHOLDER_SPLIT_RE = re.compile(rf"({_PLACEHOLDER_TOKEN})")

_PATH_CHAR = r"""[^\s"'`<>|)\]]"""
_PATH_TAIL = rf"(?:{_PLACEHOLDER_TOKEN}|{_PATH_CHAR})+"

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_TURN_HEADER_RE = re.compile(
    r"^(####[ \t]+(Human|User|Assistant|Model|Summary))[ \t]+\(([^)\n]+)\)[ \t]*$",
    re.IGNORECASE,
)
_ISO_DAY_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$")
_ISO_MONTH_PREFIX_RE = re.compile(r"^\d{4}-\d{2}(?:[^\d].*)?$")
_NON_ISO_TS_HINT_RE = re.compile(
    r"\d{1,2}:\d{2}|\d{4}[-/]\d{1,2}|^\d{9,13}$|^unknown$",
    re.IGNORECASE,
)

_BEARER_SECRET_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sk-ant-[A-Za-z0-9_-]{16,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|gho_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")"
)

_WIN_DRIVE_PREFIX = r"(?<![A-Za-z])[A-Za-z]:(?:\\|/(?!/))"
_WIN_UNC_PREFIX = r"\\\\[A-Za-z0-9_.-]+\\"
_WIN_SEG_WORD = (
    rf"(?:{_PLACEHOLDER_TOKEN}"
    r"""|[^\s"'`<>|/\\:;?,*\[\]()]"""
    r"""|\([^\s"'`<>|/\\:;?,*\[\]()]*\))+"""
)
_WIN_DIR_WORD = rf"(?![^\s/\\]*\.[A-Za-z][A-Za-z0-9]{{0,7}}[.,;:!?]?(?=[ \t])){_WIN_SEG_WORD}"
_WIN_SPACED_DIR = rf"{_WIN_DIR_WORD}(?:[ \t]+{_WIN_DIR_WORD}){{1,6}}"
_WIN_ANY_DIR = rf"{_WIN_DIR_WORD}(?:[ \t]+{_WIN_DIR_WORD}){{0,6}}"
# Separators delimit interior directories. At an unquoted leaf, stop at common
# prose boundaries, punctuation or another drive instead of swallowing the sentence.
_WIN_LEAF_SPACE = (
    r"(?<!\.)[ \t]+(?![A-Za-z]:|(?i:and|or|but|before|after|then|for|in|on|to|with|from|is)\b)"
)
_WIN_LEAF_CONTINUATION = rf"{_WIN_LEAF_SPACE}{_WIN_SEG_WORD}"
_WIN_FILE_WITH_EXT = (
    rf"(?:{_WIN_DIR_WORD}{_WIN_LEAF_SPACE}){{0,3}}"
    rf"{_WIN_SEG_WORD}\.[A-Za-z0-9]{{1,8}}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
)
_WIN_SPACED_UNQUOTED = (
    rf"{_WIN_DRIVE_PREFIX}"
    rf"(?:{_WIN_SEG_WORD}[/\\])*"
    rf"(?:{_WIN_SPACED_DIR}[/\\]"
    rf"(?:{_WIN_ANY_DIR}[/\\])*"
    rf"(?:{_WIN_FILE_WITH_EXT}|{_WIN_SEG_WORD}(?:{_WIN_LEAF_CONTINUATION}){{0,6}})"
    rf"|{_WIN_DIR_WORD}(?:{_WIN_LEAF_CONTINUATION}){{1,6}})"
)
_QUOTED_WIN_PATH = (
    rf'(?:(?<=")(?:{_WIN_UNC_PREFIX}|{_WIN_DRIVE_PREFIX})[^"\r\n<>|]+(?=")'
    rf"|(?<=')(?:{_WIN_UNC_PREFIX}|{_WIN_DRIVE_PREFIX})[^'\r\n<>|]+(?=')"
    rf"|(?<=`)(?:{_WIN_UNC_PREFIX}|{_WIN_DRIVE_PREFIX})[^`\r\n<>|]+(?=`))"
)
_VAULT_REL_PREFIX = (
    r"(?:00_raw|10_archive|20_context|30_exports|90_review|\.yourcontext|\.ctxvault)"
)
_UNIX_ROOT = r"(?:Users|home|tmp|var|Volumes|private|etc|opt|srv|root|media|run)"
_PATH_RE = re.compile(
    rf"(?:{_QUOTED_WIN_PATH}"
    rf"|(?P<win_spaced>{_WIN_SPACED_UNQUOTED})"
    rf"|{_WIN_UNC_PREFIX}{_PATH_TAIL}"
    rf"|(?<![A-Za-z])[A-Za-z]:\\{_PATH_TAIL}"
    rf"|(?<![A-Za-z])[A-Za-z]:/(?!/){_PATH_TAIL}"
    rf"|(?<![A-Za-z0-9._-])/mnt/[a-zA-Z]/{_PATH_TAIL}"
    rf"|(?P<unix>(?<![A-Za-z0-9._-])/{_UNIX_ROOT}/{_PATH_TAIL})"
    rf"|(?<![A-Za-z0-9._~-])~[/\\]{_PATH_TAIL}"
    rf"|(?<![A-Za-z0-9_]){_VAULT_REL_PREFIX}[/\\]{_PATH_TAIL})"
)
# Web URLs whose path segments look like Unix roots (`https://host/tmp/x`) must stay intact.
_HTTP_URL_SPAN_RE = re.compile(r"""https?://[^\s"'`<>|)]+""")

_URL_BASE_CHAR = r"""[^\s"'`<>|)\]?]"""
_URL_QUERY_RE = re.compile(
    rf"(https?://(?:{_PLACEHOLDER_TOKEN}|{_URL_BASE_CHAR})+)"
    rf"\?(?!\[REDACTED_QUERY\])(?:{_PLACEHOLDER_TOKEN}|{_PATH_CHAR})+"
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:"
    r"(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}"
    r"|\+\d{1,3}[\s.-]\d{1,4}[\s.-]\d{3,4}[\s.-]\d{3,4}"
    r")(?!\w)"
)

_MIN_USERNAME_LEN = 4


@dataclass(frozen=True)
class RedactionCounts:
    """Per-category redaction counters without storing any redacted input values."""

    paths: int = 0
    emails: int = 0
    phones: int = 0
    secrets: int = 0
    url_queries: int = 0
    usernames: int = 0
    extra_terms: int = 0

    def total(self) -> int:
        """Return total number of redactions across all categories."""
        return (
            self.paths
            + self.emails
            + self.phones
            + self.secrets
            + self.url_queries
            + self.usernames
            + self.extra_terms
        )

    def as_dict(self) -> dict[str, int]:
        """Return counts as a JSON-serializable dict keyed by category."""
        return {
            "paths": self.paths,
            "emails": self.emails,
            "phones": self.phones,
            "secrets": self.secrets,
            "url_queries": self.url_queries,
            "usernames": self.usernames,
            "extra_terms": self.extra_terms,
        }

    def __add__(self, other: RedactionCounts) -> RedactionCounts:
        if not isinstance(other, RedactionCounts):
            return NotImplemented
        return RedactionCounts(
            paths=self.paths + other.paths,
            emails=self.emails + other.emails,
            phones=self.phones + other.phones,
            secrets=self.secrets + other.secrets,
            url_queries=self.url_queries + other.url_queries,
            usernames=self.usernames + other.usernames,
            extra_terms=self.extra_terms + other.extra_terms,
        )


def _parse_fence_open(line: str) -> tuple[str, int] | None:
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == "`" and "`" in info:
        return None
    return (fence[0], len(fence))


def _is_fence_close(line: str, open_char: str, open_len: int) -> bool:
    match = _FENCE_CLOSE_RE.match(line)
    if match is None:
        return False
    fence = match.group(1)
    return fence[0] == open_char and len(fence) >= open_len


def _coarsen_turn_timestamps(text: str, grain: Literal["day", "month", "none"]) -> str:
    """Coarsen or strip parenthesized timestamps on `#### <Role> (...)` turn headers."""
    if "####" not in text:
        return text

    lines = text.split("\n")
    out_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    for line in lines:
        if fence_char:
            out_lines.append(line)
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue

        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            out_lines.append(line)
            continue

        match = _TURN_HEADER_RE.match(line)
        if match is None:
            out_lines.append(line)
            continue

        prefix, role, inner = match.group(1), match.group(2), match.group(3).strip()
        is_iso_day = _ISO_DAY_PREFIX_RE.match(inner) is not None
        is_iso_month = _ISO_MONTH_PREFIX_RE.match(inner) is not None
        is_chat_role = role.lower() != "summary"

        if is_iso_day:
            if grain == "day":
                out_lines.append(f"{prefix} ({inner[:10]})")
            elif grain == "month":
                out_lines.append(f"{prefix} ({inner[:7]})")
            else:
                out_lines.append(prefix)
        elif is_iso_month:
            if grain == "none":
                out_lines.append(prefix)
            else:
                out_lines.append(f"{prefix} ({inner[:7]})")
        elif is_chat_role or _NON_ISO_TS_HINT_RE.search(inner):
            out_lines.append(prefix)
        else:
            out_lines.append(line)

    return "\n".join(out_lines)


def _sub_outside_placeholders(
    text: str,
    pattern: re.Pattern[str],
    replacement: str,
) -> tuple[str, int]:
    """Run *pattern* only over text spans outside existing `[REDACTED_*]` / `[USER]` tags."""
    parts = _PLACEHOLDER_SPLIT_RE.split(text)
    if len(parts) == 1:
        return pattern.subn(replacement, text)

    total_hits = 0
    out_parts: list[str] = []
    for idx, chunk in enumerate(parts):
        if idx % 2 == 1:
            out_parts.append(chunk)
        else:
            scrubbed, hits = pattern.subn(replacement, chunk)
            total_hits += hits
            out_parts.append(scrubbed)
    return ("".join(out_parts), total_hits)


def _redact_paths(text: str) -> tuple[str, int]:
    """Replace local paths with `[REDACTED_PATH]`, leaving Unix-root segments of URLs alone."""
    url_spans = [m.span() for m in _HTTP_URL_SPAN_RE.finditer(text)]
    hits = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal hits
        if match.group("unix") is not None:
            start = match.start()
            if any(lo < start < hi for lo, hi in url_spans):
                return match.group(0)
        hits += 1
        if match.group("win_spaced") and match[0].endswith("."):
            return "[REDACTED_PATH]."
        return "[REDACTED_PATH]"

    return (_PATH_RE.sub(_replace, text), hits)


def _current_os_username() -> str:
    try:
        return getpass.getuser().strip()
    except Exception:
        return ""


@lru_cache(maxsize=64)
def _compile_username_pattern_cached(
    os_user: str,
    extra_usernames: tuple[str, ...],
) -> re.Pattern[str] | None:
    candidates = (os_user, *extra_usernames)
    deduped: list[str] = []
    seen_lower: set[str] = set()
    for raw in candidates:
        name = raw.strip()
        if len(name) < _MIN_USERNAME_LEN:
            continue
        lowered = name.lower()
        if lowered not in seen_lower:
            seen_lower.add(lowered)
            deduped.append(name)

    if not deduped:
        return None

    deduped.sort(key=len, reverse=True)
    branches: list[str] = []
    for name in deduped:
        left = r"\b" if name[0].isalnum() else r"(?<!\w)"
        right = r"\b" if name[-1].isalnum() else r"(?!\w)"
        branches.append(f"{left}{re.escape(name)}{right}")
    return re.compile("|".join(branches), re.IGNORECASE)


def _compile_username_pattern(extra_usernames: Sequence[str]) -> re.Pattern[str] | None:
    return _compile_username_pattern_cached(_current_os_username(), tuple(extra_usernames))


@lru_cache(maxsize=64)
def _compile_extra_terms_pattern_cached(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    deduped: list[str] = []
    seen_lower: set[str] = set()
    for term in terms:
        if not term or not term.strip():
            continue
        lowered = term.lower()
        if lowered not in seen_lower:
            seen_lower.add(lowered)
            deduped.append(term)

    if not deduped:
        return None

    deduped.sort(key=len, reverse=True)
    return re.compile("|".join(re.escape(t) for t in deduped), re.IGNORECASE)


def _compile_extra_terms_pattern(terms: Sequence[str]) -> re.Pattern[str] | None:
    return _compile_extra_terms_pattern_cached(tuple(terms))


def sanitize_text(
    text: str,
    privacy: QueryPrivacy,
    *,
    extra_usernames: Sequence[str] = (),
) -> tuple[str, RedactionCounts]:
    """Scrub secrets, paths, URL queries, PII, usernames, and extra terms per *privacy*."""
    if not text:
        return ("", RedactionCounts())

    scrubbed = text
    paths = 0
    emails = 0
    phones = 0
    secrets = 0
    url_queries = 0
    usernames = 0
    extra_terms = 0

    # Secrets run first so tokens inside headers, paths, or URL queries are caught cleanly.
    if privacy.scrub_pii:
        scrubbed, bearer_hits = _BEARER_SECRET_RE.subn("Bearer [REDACTED_SECRET]", scrubbed)
        scrubbed, token_hits = _SECRET_TOKEN_RE.subn("[REDACTED_SECRET]", scrubbed)
        secrets = bearer_hits + token_hits

    if privacy.redact_paths:
        scrubbed, paths = _redact_paths(scrubbed)

    if privacy.scrub_pii:
        scrubbed, url_queries = _URL_QUERY_RE.subn(r"\1?[REDACTED_QUERY]", scrubbed)
        scrubbed, emails = _EMAIL_RE.subn("[REDACTED_EMAIL]", scrubbed)
        scrubbed, phones = _PHONE_RE.subn("[REDACTED_PHONE]", scrubbed)

        user_pattern = _compile_username_pattern(extra_usernames)
        if user_pattern is not None:
            scrubbed, usernames = _sub_outside_placeholders(scrubbed, user_pattern, "[USER]")

    extra_pattern = _compile_extra_terms_pattern(privacy.extra_redact_terms)
    if extra_pattern is not None:
        scrubbed, extra_terms = _sub_outside_placeholders(
            scrubbed, extra_pattern, "[REDACTED_TERM]"
        )

    scrubbed = _coarsen_turn_timestamps(scrubbed, privacy.keep_dates_grain)

    counts = RedactionCounts(
        paths=paths,
        emails=emails,
        phones=phones,
        secrets=secrets,
        url_queries=url_queries,
        usernames=usernames,
        extra_terms=extra_terms,
    )
    return (scrubbed, counts)
