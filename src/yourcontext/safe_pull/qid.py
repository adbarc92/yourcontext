"""Deterministic quasi-identifier detection, coarsening and session accounting."""

import json
import os
import re
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from yourcontext.vault import resolve_existing_vault_paths

from .config import _write_atomic

QidRisk = Literal["NONE", "LOW", "HIGH"]


@dataclass(frozen=True)
class QidAssessment:
    risk: QidRisk
    tags: tuple[str, ...]


_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTH_NUMBERS = {name[:3]: i for i, name in enumerate(_MONTHS, 1)}
_MONTH = "(?:" + "|".join(_MONTHS) + "|" + "|".join(_MONTH_NUMBERS) + r"|sept)\.?"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
_DATE = re.compile(
    r"\b(?:(\d{4})-(0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    rf"|(?:({_MONTH})\s+{_DAY}|{_DAY}\s+({_MONTH})),?\s+(\d{{4}}))\b",
    re.I,
)
_BAND = re.compile(r"<\$1k|\$1k-\$10k|\$10k-\$100k|\$100k\+|\[REDACTED_AMOUNT\]")
_AMOUNT = re.compile(
    r"(?:[$£€]|(?:USD|EUR|GBP)\b)\s*([0-9]+(?:,\d{3})*(?:\.\d+)?)([kKmMbB]?)\b"
)
_FIGURE = re.compile(rf"{_BAND.pattern}|{_AMOUNT.pattern}")


def coarsen_text(text: str, *, compartment: str, strict_amount_redaction: bool = False) -> str:
    work = compartment == "work"

    def date(match: re.Match[str]) -> str:
        year, month, first, second, written_year = match.groups()
        number = int(month) if month else _MONTH_NUMBERS[(first or second)[:3].lower()]
        period = f"{number:02d}" if work else f"Q{(number - 1) // 3 + 1}"
        return f"{year or written_year}-{period}"

    def amount(match: re.Match[str]) -> str:
        if strict_amount_redaction:
            return "[REDACTED_AMOUNT]"
        if match[1] is None:
            return match.group()  # Already banded or redacted.
        raw_num = match[1].replace(",", "")
        scale = {"": 1.0, "k": 1e3, "m": 1e6, "b": 1e9}[match[2].lower()]
        try:
            value = float(raw_num) * scale
        except ValueError:
            return "$100k+"
        if value < 1_000.0:
            return "<$1k"
        if value < 10_000.0:
            return "$1k-$10k"
        if value < 100_000.0:
            return "$10k-$100k"
        return "$100k+"

    text = _DATE.sub(date, text)
    return text if work else _FIGURE.sub(amount, text)


_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_EMPLOYER = re.compile(
    r"\b(?i:(?:work(?:s|ed|ing)?|employed|employment|job|role|tenure|interned)"
    r"\s+(?:at|for|with|by)|former(?:ly)?\s+(?:\w+\s+){0,4}at|my employer (?:is|was))"
    r"\s+(?:[A-Z][\w&.-]+|\d+\s+(?:years?|months?))"
    r"|\b(?i:i joined)\s+[A-Z]\w+.{0,40}\b(?:in|since)\s+\d{4}\b"
    r"|\b(?i:(?:work(?:ed|ing)?|employed)\b.{0,45}\b(?:for \d+ years?|since \d{4}))"
)
_EDUCATION = re.compile(
    r"\b(?:university|college|graduat(?:e[ds]?|ing|ion)|degree|bachelor'?s?|master'?s?|"
    r"ph\.?d|mba|class of)\b",
    re.I,
)
_RESIDENCE = re.compile(
    r"\b(?:liv(?:e[ds]?|ing)|mov(?:e[ds]?|ing)|resid(?:e[ds]?|ing)|grew up|"
    r"raised|born|based)\s+(?:in|at|to|from|near)\s+\w+|\b(?:hometown|my address)\b",
    re.I,
)
_LOCATION = re.compile(
    r"\b[A-Z][a-z]+,\s*[A-Z]{2}\b|"
    r"\b\d+\s+(?:\w+\s+){1,4}(?i:street|st|road|rd|avenue|ave|lane|ln|drive|dr|blvd)\b"
)
_FAMILY = re.compile(
    r"\b(?:mother|father|mom|dad|parents?|siblings?|sister|brother|wife|husband|spouse|"
    r"partner|daughter|son|children|child|grandparents?|grandmother|grandfather)\b",
    re.I,
)
_EVENT = re.compile(
    r"\b(?:born|died|passed away|married|wedding|moved|lives?|visited|graduated|"
    r"diagnosed|hospitalized|birthday|funeral|retired)\b",
    re.I,
)
_IDENTIFIER = re.compile(
    r"\b(?:policy|account|acct|mrn|medical record|ticket|case)"
    r"(?:\s*(?:id|number|no\.?|num))?(?:\s+(?:is|was)\b)?\s*[:#=-]?\s*"
    r"(?=[\w./-]*\d)[\w./-]+\b",
    re.I,
)
_AGE = re.compile(
    r"\b(?:age[d]?(?: is| of)?[: ]+\d{1,3}|(?:i am|i['’]m|i turned|i was)\s+\d{1,3}|"
    r"\d{1,3}[ -](?:years?[ -]old|y/?o))\b",
    re.I,
)
_BIRTH = re.compile(r"\b(?:dob|date of birth|born|birthday)\b", re.I)
_PAY = re.compile(
    r"\b(?:salary|paycheck|compensation|base pay|earn(?:ed|ing)?|income|net[ -]worth|"
    r"wages?|annual pay)\b",
    re.I,
)
_NAME = re.compile(r"\b[A-Z][a-z]\w*(?:[ \t]+[A-Z][a-z]\w*)+\b")
_PERSONAL = re.compile(r"\b(?:my|i|mine|our)\b", re.I)
_PAY_FIGURE = re.compile(r"\b(?:\d+(?:\.\d+)?[kKmM]|\d{1,3}(?:,\d{3})+|\d{3,})\b")
_PERIOD = re.compile(r"\b(?:\d{4}-(?:Q[1-4]|\d{2}(?:-\d{2})?)|(?:19|20)\d{2})\b")


# Education requires a year, and addresses include a street suffix.
# A band can join words when removed, so always admit it.
_QID_GATE = re.compile(
    r"[$£€]|USD|EUR|GBP|\[REDACTED_AMOUNT\]|"
    r"\b(?:[A-Z][a-z]+,\s*[A-Z]{2}|[A-Z][a-z]\w*[ \t]+[A-Z][a-z]|(?:19|20)\d\d\b|"
    r"(?i:work(?:s|ed|ing)?\s|for \d+ years?|since \d{4}|employ|job|role|tenure|interned|"
    r"former|my\b|i\b|street|st\b|road|rd\b|avenue|ave\b|lane|ln\b|drive|dr\b|blvd|"
    r"liv|mov|resid|grew up|raised|born|based|hometown|"
    r"mother|father|mom|dad|parent|sibling|sister|brother|wife|husband|spouse|partner|"
    r"daughter|son\b|child|grand|age|years?[ -]old|y/?o\b|dob|date of birth|birthday|"
    r"salary|paycheck|compensation|base pay|earn|income|net[ -]worth|wage|annual pay|"
    r"policy|account|acct|mrn|medical record|ticket|case))"
)
_NO_QID = QidAssessment("NONE", ())


_HAS_DIGIT = re.compile(r"\d")


def assess_qid(text: str, *, compartment: str = "unclassified") -> QidAssessment:
    """Return coarse tags only. Reassess after aliasing and coarsening."""
    if not _QID_GATE.search(text):
        return _NO_QID
    tags: list[str] = []
    high = False
    has_digit = _HAS_DIGIT.search(text) is not None
    year = _YEAR.search(text) if has_digit else None
    if _EMPLOYER.search(text):
        tags.append("employer_tenure")
        high = True
    if year and _EDUCATION.search(text):
        tags.append("education_bio")
        high = True
    location = _LOCATION.search(text)
    if _RESIDENCE.search(text) or (location and (year or _PERSONAL.search(text))):
        tags.append("geo_anchor")

    # Keep a single weak cue for bands, without mistaking their digits for exact pay.
    raw = _BAND.sub("", text) if ("$" in text or "[REDACTED_AMOUNT]" in text) else text
    pay = _PAY.search(raw) if has_digit else None
    amount = _AMOUNT.search(raw) if has_digit else None
    family = _FAMILY.search(text)
    age = (
        (_AGE.search(raw) or (family and re.search(r"\b(?:is|turned)\s+\d{1,3}\b", raw)))
        if has_digit
        else None
    )
    if (
        age
        or (
            has_digit
            and _BIRTH.search(raw)
            and (_DATE.search(raw) or re.search(r"\d+/\d+/\d+", raw))
        )
        or (pay and _PAY_FIGURE.search(_PERIOD.sub("", raw)))
        or (amount and (pay or _PERSONAL.search(raw)))
    ):
        tags.append("exact_bio_num")
        high = True
    elif amount or raw != text or (year and _BIRTH.search(raw)):
        tags.append("exact_bio_num")
    if family and (_EVENT.search(text) or location or year or age):
        tags.append("family_bio")
    if has_digit and _IDENTIFIER.search(text):
        tags.append("case_account_id")
        high = True
    if len(set(_NAME.findall(text))) >= 2:
        tags.append("proper_noun_chain")
        high |= compartment != "work"

    risk: QidRisk = "HIGH" if high or len(tags) >= 2 else "LOW" if tags else "NONE"
    return QidAssessment(risk, tuple(tags))


_TTL_SECONDS = 14_400


def _session_path(vault_dir: Path) -> Path:
    return resolve_existing_vault_paths(vault_dir).meta_dir / "safe_pull_session.json"


@contextmanager
def _session_lock(path: Path) -> Iterator[None]:
    # Lock a stable sibling because replacement changes the session file's identity.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock, including on errors.


class SessionQidBudget:
    """Share charges between processes, or isolate them in memory for read-only audits."""

    def __init__(self, vault_dir: Path, *, read_only: bool = False) -> None:
        self._path = _session_path(vault_dir)
        self._read_only = read_only
        self._charged: set[str] = set()
        self._updated_at = 0.0
        self._cached_sig: tuple[int, int, int] | None = None

    def _active_handles(self, now: float, *, use_cache: bool = False) -> set[str]:
        if self._read_only:
            updated_at = self._updated_at
            charged = self._charged
        else:
            if use_cache:
                try:
                    st = self._path.stat()
                except FileNotFoundError:
                    self._cached_sig = None
                    self._charged = set()
                    self._updated_at = 0.0
                    return set()
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                if sig == self._cached_sig:
                    return set(self._charged) if now - self._updated_at < _TTL_SECONDS else set()
            try:
                with self._path.open("r", encoding="utf-8") as fh:
                    fstat = os.fstat(fh.fileno()) if use_cache else None
                    state = json.load(fh)
            except FileNotFoundError:
                self._cached_sig = None
                self._charged = set()
                self._updated_at = 0.0
                return set()
            updated_at = state["updated_at"]
            charged = set(state["handles"])
            if use_cache and fstat is not None:
                self._cached_sig = (fstat.st_mtime_ns, fstat.st_size, fstat.st_ino)
                self._updated_at = updated_at
                self._charged = set(charged)
        return charged if now - updated_at < _TTL_SECONDS else set()

    @property
    def points_used(self) -> int:
        return len(self._active_handles(time.time(), use_cache=True))

    def charge_handles(
        self, handles: Sequence[tuple[str, QidRisk]], *, max_points: int
    ) -> tuple[set[str], set[str]]:
        if self._read_only:
            return self._charge(handles, max_points)
        with _session_lock(self._path):
            return self._charge(handles, max_points)

    def _charge(
        self, handles: Sequence[tuple[str, QidRisk]], max_points: int
    ) -> tuple[set[str], set[str]]:
        now = time.time()
        charged = self._active_handles(now)
        permitted: set[str] = set()
        blocked = {handle for handle, risk in handles if risk == "HIGH"}
        for handle, risk in handles:
            if handle in blocked:
                continue
            if risk == "LOW":
                if handle not in charged and len(charged) >= max_points:
                    blocked.add(handle)
                    continue
                charged.add(handle)
            permitted.add(handle)

        if self._read_only:
            self._charged = charged
            self._updated_at = now
        else:
            state = {"updated_at": now, "handles": sorted(charged)}
            _write_atomic(self._path, json.dumps(state))
            # Invalidate cache so a concurrent writer replacing the file cannot alias stale state.
            self._cached_sig = None
            self._charged = set()
            self._updated_at = 0.0
        return permitted - blocked, blocked


def reset_session_budget(vault_dir: Path) -> None:
    path = _session_path(vault_dir)
    if path.exists():
        with _session_lock(path):
            path.unlink(missing_ok=True)
