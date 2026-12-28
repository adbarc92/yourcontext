"""Deterministic four-facet classification of SafePull atoms.

Every facet fails closed: ambiguity lands in a locked compartment or a raised shield.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal, cast, get_args

from .atomizer import RawAtom
from .config import DomainProfile, SafePullPolicy
from .qid import QidRisk, assess_qid

DomainCompartment = Literal[
    "work", "career", "finance", "legal", "health", "personal", "unclassified", "secret_tainted"
]
EpistemicRole = Literal[
    "goal", "decision", "constraint", "preference", "principle", "idea", "reference",
    "narrative_episode",
]
PsychShield = Literal["NONE", "ELEVATED", "BLOCKED"]

LOCKED_COMPARTMENTS: frozenset[str] = frozenset(
    {"career", "finance", "legal", "health", "personal", "unclassified"}
)
SENSITIVE_COMPARTMENTS: frozenset[str] = frozenset(
    {"health", "personal", "finance", "legal", "career"}
)
POSITIVE_EPISTEMIC_ROLES: frozenset[str] = frozenset(
    {"goal", "decision", "constraint", "preference", "principle", "idea"}
)

_COMPARTMENTS: frozenset[str] = frozenset(get_args(DomainCompartment))


@dataclass(frozen=True)
class AtomClassification:
    domain_compartment: DomainCompartment
    epistemic_role: EpistemicRole
    psych_shield: PsychShield
    qid_risk: QidRisk
    qid_tags: tuple[str, ...]


def _rx(*terms: str, flags: int = re.I) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(terms) + r")\b", flags)


# Facet 1: domain compartment -------------------------------------------------------------

_SECRETS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bPRIVATE KEY\b|-----BEGIN [A-Z ]+-----"),
    re.compile(r"\b[A-Z][A-Z0-9_]*(?:_KEY|_TOKEN|_SECRET|PASSWORD|_PASS|_PWD)\s*=\s*\S"),
    re.compile(r"\b(?:password|passwd|passphrase|pwd)\s*[=:]\s*\S", re.I),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@", re.I),
    _rx(
        r"seed phrase",
        r"recovery phrase",
        r"mnemonic phrase",
        r"wallet seed",
        r"(?:12|24)[- ]word (?:seed|phrase|mnemonic)",
    ),
)

# Check cheap prefixes first, including the credential separator in a URL.
_SECRET_GATE = re.compile(
    r"\b(?:sk-|gh[pousr]_|github_pat_|AIza|AKIA|ASIA|xox|eyJ|PRIVATE KEY|[A-Z][A-Z0-9_]+\s*=|"
    r"(?i:pass|pwd|seed|recovery|mnemonic|wallet|12|24))|-----BEGIN|://[^\s/:@]+:"
)
_ANY_SECRET_RE = re.compile(
    "|".join(f"(?i:{p.pattern})" if p.flags & re.I else p.pattern for p in _SECRETS)
)

# Strong cues count on one hit; moderate cues need two distinct hits.
_STRONG_TERMS: dict[str, tuple[str, ...]] = {
    "health": (
        r"doctors?",
        r"physicians?",
        r"nurses?",
        r"clinic(?:al|s)?",
        r"hospital(?:s|i[sz]ed)?",
        r"diagnos(?:is|ed|es)",
        r"prescri(?:ption|ptions|bed)",
        r"dosages?",
        r"medications?",
        r"meds",
        r"blood (?:pressure|test|work|sugar)",
        r"symptoms?",
        r"surgery",
        r"therap(?:y|ist|ists)",
        r"psychiatri(?:st|c)",
        r"mental health",
        r"antidepressants?",
        r"ssris?",
        r"pharmacy",
        r"illness",
        r"diseases?",
        r"cancer",
        r"diabet(?:es|ic)",
        r"insulin",
        r"adhd",
        r"migraines?",
        r"panic attacks?",
        r"urgent care",
        r"chronic (?:pain|illness|fatigue)",
        r"mri",
        r"biopsy",
    ),
    "legal": (
        r"lawyers?",
        r"attorneys?",
        r"lawsuits?",
        r"sued",
        r"suing",
        r"litigation",
        r"court (?:date|case|order|hearing)",
        r"subpoena(?:ed)?",
        r"custody",
        r"divorce[ds]?",
        r"deposition",
        r"plaintiff",
        r"defendant",
        r"legal counsel",
        r"arrest(?:ed)?",
        r"police report",
        r"criminal record",
        r"probation",
        r"restraining order",
        r"immigration status",
        r"visa status",
    ),
    "finance": (
        r"salary",
        r"paychecks?",
        r"bank (?:account|statement|balance)s?",
        r"credit (?:card|score)s?",
        r"mortgage",
        r"loans?",
        r"debts?",
        r"tax (?:return|bill|refund)s?",
        r"taxes",
        r"irs",
        r"401\(?k\)?",
        r"roth ira",
        r"brokerage",
        r"net[ -]worth",
        r"bankrupt(?:cy)?",
        r"savings account",
        r"routing number",
        r"rent payment",
    ),
    "personal": (
        r"wife",
        r"husband",
        r"girlfriend",
        r"boyfriend",
        r"my (?:mom|dad|mother|father|parents|sister|brother|son|daughter|kids?|children|"
        r"family|partner|spouse|ex)",
        r"dating",
        r"break ?up",
        r"wedding",
        r"pregnan(?:t|cy)",
        r"funeral",
        r"religio(?:n|us)",
        r"church",
        r"sexual(?:ity)?",
        r"home address",
        r"diary",
        r"journal entry",
    ),
    "career": (
        r"job (?:interview|offer|search|hunt)s?",
        r"resume",
        r"recruiters?",
        r"performance review",
        r"promot(?:ion|ed)",
        r"laid off",
        r"layoffs?",
        r"fired",
        r"quit my job",
        r"resign(?:ed|ation)?",
        r"my (?:manager|boss)",
        r"severance",
        r"hiring manager",
        r"offer letter",
        r"career change",
        r"notice period",
    ),
}
_MODERATE_TERMS: dict[str, tuple[str, ...]] = {
    "health": (
        r"health",
        r"sick",
        r"pain",
        r"sleep",
        r"appointment",
        r"fever",
        r"weight",
        r"diet",
        r"workout",
        r"recovery",
        r"injur(?:y|ed)",
    ),
    "legal": (
        r"legal",
        r"contracts?",
        r"liability",
        r"dispute",
        r"lease",
        r"tenant",
        r"landlord",
        r"court",
    ),
    "finance": (
        r"budget", r"money", r"savings", r"spending", r"income", r"expenses?", r"bills?",
        r"rent", r"invest(?:ing|ment|ments)?", r"stocks?", r"payments?",
    ),
    "personal": (
        r"friends?",
        r"weekend",
        r"vacation",
        r"birthday",
        r"house",
        r"kids?",
        r"personal",
        r"relationship",
        r"family",
        r"love",
        r"hobby",
    ),
    "career": (
        r"career",
        r"interviews?",
        r"raise",
        r"manager",
        r"boss",
        r"colleagues?",
        r"coworkers?",
        r"job",
        r"employer",
        r"hiring",
        r"linkedin",
    ),
}
_STRONG = {name: _rx(*terms) for name, terms in _STRONG_TERMS.items()}
_MODERATE = {name: _rx(*terms) for name, terms in _MODERATE_TERMS.items()}
_CURRENCY = r"[$£€]\s?\d"
_MODERATE["finance"] = re.compile(_MODERATE["finance"].pattern + "|" + _CURRENCY, re.I)

# Fail-closed rank: the more sensitive compartment wins ties.
_PRECEDENCE: tuple[str, ...] = ("health", "legal", "finance", "personal", "career")
_RANK: dict[str, int] = {
    name: rank
    for rank, name in enumerate(("secret_tainted", *_PRECEDENCE, "unclassified", "work"))
}

_SOFTWARE_TERMS: tuple[str, ...] = (
    r"code",
    r"coding",
    r"apis?",
    r"endpoints?",
    r"cli",
    r"sdk",
    r"sqlite",
    r"fts5",
    r"databases?",
    r"postgres(?:ql)?",
    r"mongodb",
    r"schemas?",
    r"index(?:es|ing|ed)?",
    r"quer(?:y|ies)",
    r"latency",
    r"throughput",
    r"search",
    r"cach(?:e|es|ing)",
    r"refactor(?:ing|ed)?",
    r"deploy(?:s|ed|ment)?",
    r"releases?",
    r"ship(?:ping)?",
    r"builds?",
    r"tests?",
    r"ci",
    r"repo(?:sitory)?",
    r"git",
    r"commits?",
    r"pull requests?",
    r"bugs?",
    r"features?",
    r"architecture",
    r"design doc",
    r"roadmap",
    r"products?",
    r"users",
    r"mvp",
    r"launch(?:es|ed|ing)?",
    r"pricing",
    r"customers?",
    r"market(?:ing)?",
    r"strategy",
    r"competitors?",
    r"revenue",
    r"tool(?:s|ing)?",
    r"scripts?",
    r"librar(?:y|ies)",
    r"dependenc(?:y|ies)",
    r"frameworks?",
    r"python",
    r"rust",
    r"typescript",
    r"javascript",
    r"docker",
    r"kubernetes",
    r"servers?",
    r"backend",
    r"frontend",
    r"ui",
    r"ux",
    r"open[- ]source",
    r"plugins?",
    r"extensions?",
    r"browser",
    r"acid",
    r"runtime",
    r"outputs?",
    r"drafts?",
    r"blog posts?",
    r"articles?",
    r"essays?",
    r"docs",
    r"documentation",
    r"newsletter",
    r"specs?",
    r"outlines?",
    r"prose",
    r"bullets?",
    r"tables?",
)
_WORK_SOFTWARE = _rx(*_SOFTWARE_TERMS)
_WORK_GENERAL = _rx(
    *_SOFTWARE_TERMS,
    r"blueprints?",
    r"cabinetry",
    r"deliverables?",
    r"milestones?",
    r"checklists?",
    r"workflows?",
    r"sops?",
    r"briefings?",
    r"playbooks?",
    r"schedules?",
    r"manuscripts?",
    r"editorial",
    r"revisions?",
    r"proposals?",
    r"clients?",
    r"stakeholders?",
    # Plural only: a singular "operation" is often the owner's own surgery.
    r"operations",
    r"logistics",
    r"curriculum",
    r"syllabus",
    r"workshops?",
    r"prototypes?",
    r"specifications?",
    r"invoices?",
)
_WORK_MEDICAL = _rx(
    r"clinical",
    r"triage",
    r"differential diagnos[ie]s",
    r"soap",
    r"charting",
    r"(?:ward )?rounds",
    r"pathology",
    r"radiology",
    r"pharmacology",
    r"treatment guidelines?",
    r"medical literature",
    r"cme",
    r"icd",
    r"cpt",
    r"protocols?",
    r"clinics?",
)
_WORK_LEGAL = _rx(
    r"(?:motion )?briefs?",
    r"discovery",
    r"dockets?",
    r"depositions?",
    r"precedents?",
    r"statutes?",
    r"regulatory compliance",
    r"compliance checklists?",
    r"contract drafting",
    r"redlin(?:e|es|ed|ing)",
    r"counsel",
    r"filings?",
    r"arbitration",
    r"due diligence",
    r"commercial contracts?",
    r"opinion letters?",
    r"closing checklists?",
)
_WORK_RESEARCH = _rx(
    r"hypothes[ie]s",
    r"methodolog(?:y|ies)",
    r"literature reviews?",
    r"peer reviews?",
    r"manuscripts?",
    r"datasets?",
    r"statistical significance",
    r"p[- ]values?",
    r"ablations?",
    r"citations?",
    r"grant proposals?",
    r"lab notebooks?",
    r"protocols?",
    r"preprints?",
    r"arxiv",
    r"symposium",
    r"thes[ie]s",
    r"dissertations?",
    r"experiments?",
    r"control groups?",
)
_WORK_PATTERNS: dict[DomainProfile, re.Pattern[str]] = {
    "general": _WORK_GENERAL,
    "software": _WORK_SOFTWARE,
    "medical": _WORK_MEDICAL,
    "legal": _WORK_LEGAL,
    "research": _WORK_RESEARCH,
}
# Case-sensitive twins for lowercased ASCII text.
_ASCII_WORK_PATTERNS: dict[DomainProfile, re.Pattern[str]] = {
    profile: re.compile(pattern.pattern) for profile, pattern in _WORK_PATTERNS.items()
}

# Professions whose daily vocabulary overlaps a sensitive compartment.
_PROFILE_COMPARTMENT: dict[DomainProfile, DomainCompartment] = {
    "medical": "health",
    "legal": "legal",
}
# The owner's own case stays locked even when it uses professional vocabulary.
_OWN_MATTER: dict[DomainCompartment, re.Pattern[str]] = {
    "health": _rx(
        r"my (?:own )?(?:doctors?|physicians?|therap(?:y|ists?)|psychiatrists?|prescriptions?|"
        r"medications?|meds|dosages?|diagnos[ie]s|symptoms?|surgery|illness|biopsy|mri|"
        r"mental health|blood (?:pressure|tests?|work|sugar))",
        r"i(?:'ve| have)? (?:was|been|got) (?:diagnosed|prescribed|hospitali[sz]ed)",
    ),
    "legal": _rx(
        r"my (?:own )?(?:lawyers?|attorneys?|legal counsel|lawsuits?|divorce|custody|arrest|"
        r"probation|landlord|lease|(?:immigration|visa) status|court (?:date|case|order|hearing))",
        r"i(?:'ve| have)? (?:was|been|got) (?:sued|arrested|subpoenaed|divorced)",
    ),
}


def _sensitive_gate() -> re.Pattern[str]:
    # Factor the first literal so a word tests just its own branch of the alternation.
    groups: dict[str, list[str]] = {}
    for terms in (*_STRONG_TERMS.values(), *_MODERATE_TERMS.values()):
        for term in terms:
            groups.setdefault(term[0], []).append(term[1:])
    words = _rx(*(f"{head}(?:{'|'.join(tails)})" for head, tails in groups.items()))
    return re.compile(words.pattern + "|" + _CURRENCY, re.I)


_ANY_SENSITIVE_GATE_RE = _sensitive_gate()
_ASCII_SENSITIVE_GATE = re.compile(_ANY_SENSITIVE_GATE_RE.pattern)


def _hits(pattern: re.Pattern[str], text: str, *, limit: int | None = None) -> int:
    distinct: set[str] = set()
    for match in pattern.finditer(text):
        distinct.add(match.group().casefold())
        if len(distinct) == limit:
            break
    return len(distinct)


def _sensitive_scores(
    text: str,
    *,
    strong_only: bool = False,
    exempt: DomainCompartment | None = None,
    text_lower: str | None = None,
    is_ascii: bool | None = None,
) -> tuple[DomainCompartment | None, bool]:
    """Short-circuit thresholds, but preserve full weighted scores for competing domains.

    ``exempt`` skips one compartment; every other sensitive compartment still counts.
    """
    ascii_flag = text.isascii() if is_ascii is None else is_ascii
    if not (
        _ASCII_SENSITIVE_GATE.search(text.lower() if text_lower is None else text_lower)
        if ascii_flag
        else _ANY_SENSITIVE_GATE_RE.search(text)
    ):
        return None, False
    eligible: list[str] = []
    any_hit = False
    for name in _PRECEDENCE:
        if name == exempt:
            continue
        if _STRONG[name].search(text):
            eligible.append(name)
            any_hit = True
        elif not strong_only:
            moderate = _hits(_MODERATE[name], text, limit=2)
            any_hit |= moderate > 0
            if moderate == 2:
                eligible.append(name)
    if not eligible:
        return None, any_hit

    def score(name: str) -> int:
        return 2 * _hits(_STRONG[name], text) + (
            0 if strong_only else _hits(_MODERATE[name], text)
        )

    winner = eligible[0] if len(eligible) == 1 else max(eligible, key=score)
    return cast(DomainCompartment, winner), True


# Globs -----------------------------------------------------------------------------------


def _normalize_path(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _segment_regex(segment: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            while index + 1 < len(segment) and segment[index + 1] == "*":
                index += 1
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[" and (close := segment.find("]", index + 2)) != -1:
            body = segment[index + 1 : close]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            index = close
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)


@lru_cache(maxsize=512)
def _glob_regex(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    """Translate a POSIX glob where ``**`` spans zero or more whole path segments."""
    parts = _normalize_path(pattern).split("/")
    out: list[str] = []
    for position, part in enumerate(parts):
        last = position == len(parts) - 1
        if part == "**":
            out.append(".*" if last else "(?:[^/]*/)*")
        else:
            out.append(_segment_regex(part) + ("" if last else "/"))
    return re.compile("".join(out), re.I if ignore_case else 0)


def _glob_match(relpath: str, pattern: str, *, ignore_case: bool) -> bool:
    try:
        regex = _glob_regex(pattern, ignore_case)
    except re.error:
        # A broken pattern must not silently disable a block rule.
        return ignore_case
    return regex.fullmatch(_normalize_path(relpath)) is not None


def _folder_override(relpath: str, policy: SafePullPolicy) -> DomainCompartment | None:
    matched: list[DomainCompartment] = []
    for pattern, value in policy.classification.folder_overrides.items():
        if _glob_match(relpath, pattern, ignore_case=True):
            name = value.strip().casefold()
            compartment = name if name in _COMPARTMENTS else "unclassified"
            matched.append(cast(DomainCompartment, compartment))
    if not matched:
        return None
    return min(matched, key=_RANK.__getitem__)


@dataclass(frozen=True)
class _DocumentRules:
    override: DomainCompartment | None
    blocked: bool
    work_context: bool
    deny_terms: tuple[str, ...]
    psych_terms: tuple[str, ...]
    work_profile: DomainProfile
    work_path: bool  # Matched `work_globs` itself, not just the default context globs.
    work_terms: re.Pattern[str] | None
    work_pattern: re.Pattern[str]
    ascii_work_pattern: re.Pattern[str]


@lru_cache(maxsize=64)
def _work_terms_regex(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    cleaned = [re.escape(_normalize_text(t.strip())) for t in terms if t.strip()]
    if not cleaned:
        return None
    # Lookarounds, not \b: a term may start or end with punctuation, such as "C++".
    return re.compile(r"(?<!\w)(?:" + "|".join(cleaned) + r")(?!\w)", re.I)


def _document_rules(relpath: str, policy: SafePullPolicy) -> _DocumentRules:
    rules = policy.classification
    work_path = any(_glob_match(relpath, g, ignore_case=False) for g in rules.work_globs)
    return _DocumentRules(
        override=_folder_override(relpath, policy),
        blocked=any(_glob_match(relpath, g, ignore_case=True) for g in rules.hard_block_globs),
        work_context=work_path
        or any(_glob_match(relpath, g, ignore_case=False) for g in rules.allow_work_context_globs),
        deny_terms=tuple(t.strip().casefold() for t in rules.extra_deny_terms if t.strip()),
        psych_terms=tuple(t.strip().casefold() for t in rules.extra_psych_terms if t.strip()),
        work_profile=rules.work_profile,
        work_path=work_path,
        work_terms=_work_terms_regex(tuple(rules.work_terms)),
        work_pattern=_WORK_PATTERNS[rules.work_profile],
        ascii_work_pattern=_ASCII_WORK_PATTERNS[rules.work_profile],
    )


def _matches_work_terms(text: str, rules: _DocumentRules) -> bool:
    return rules.work_terms is not None and rules.work_terms.search(text) is not None


def _matches_profile(text: str, rules: _DocumentRules, text_lower: str | None) -> bool:
    """``text_lower`` is set only for ASCII text, where it enables the cheaper pattern."""
    if text_lower is not None:
        return rules.ascii_work_pattern.search(text_lower) is not None
    return rules.work_pattern.search(text) is not None


def _professional_exemption(
    text: str, rules: _DocumentRules, text_lower: str | None
) -> DomainCompartment | None:
    """Compartment that this text's professional vocabulary must not trigger, if any."""
    compartment = _PROFILE_COMPARTMENT.get(rules.work_profile)
    if compartment is None or _OWN_MATTER[compartment].search(text):
        return None
    if (
        rules.work_path
        or _matches_work_terms(text, rules)
        or _matches_profile(text, rules, text_lower)
    ):
        return compartment
    return None


def _domain(
    text: str,
    rules: _DocumentRules,
    *,
    text_lower: str | None = None,
    is_ascii: bool | None = None,
) -> DomainCompartment:
    if rules.blocked or (_SECRET_GATE.search(text) and _ANY_SECRET_RE.search(text)):
        return "secret_tainted"
    if rules.deny_terms:
        folded = text.casefold()
        if any(term in folded for term in rules.deny_terms):
            return "secret_tainted"
    if rules.override is not None:
        return rules.override
    ascii_flag = text.isascii() if is_ascii is None else is_ascii
    lower: str | None = None
    if ascii_flag:
        lower = text.lower() if text_lower is None else text_lower
    sensitive, any_hit = _sensitive_scores(
        text,
        exempt=_professional_exemption(text, rules, lower),
        text_lower=lower,
        is_ascii=ascii_flag,
    )
    if sensitive is not None:
        return sensitive
    if not any_hit and (
        rules.work_context
        or _matches_work_terms(text, rules)
        or _matches_profile(text, rules, lower)
    ):
        return "work"
    return "unclassified"


def _document_prior(text: str, rules: _DocumentRules) -> DomainCompartment | None:
    """Sensitive compartment for a whole document. Secrets never spread from here."""
    if rules.override in SENSITIVE_COMPARTMENTS:
        return rules.override
    is_ascii = text.isascii()
    lower = text.lower() if is_ascii else None
    # Moderate cues pile up over long documents, so only strong cues count here.
    return _sensitive_scores(
        text,
        strong_only=True,
        exempt=_professional_exemption(text, rules, lower),
        text_lower=lower,
        is_ascii=is_ascii,
    )[0]


# Facet 2: epistemic role -----------------------------------------------------------------

_ROLE_CUES: tuple[tuple[EpistemicRole, re.Pattern[str]], ...] = (
    (
        "goal",
        re.compile(
            r"\b(?:my|our|the|main|primary|key|top|one|long-term|short-term)\s+"
            r"(?:[\w-]+\s+){0,2}?(?:goals?|objectives?|okrs?|north star)\b"
            r"|\b(?:goals?|objectives?)\s*:"
            r"|\b(?:i|we)\s+(?:aim|am aiming|are aiming|want)\s+to\s+"
            r"(?:ship|build|reach|launch|finish|publish|create|achieve|grow|hit|deliver)\b"
            r"|\b(?:i|we)\s+(?:aim|am aiming|are aiming)\s+to\b",
            re.I,
        ),
    ),
    (
        "decision",
        _rx(
            r"decided",
            r"decision",
            r"decide to",
            r"chose",
            r"chosen",
            r"opted",
            r"settled on",
            r"went with",
            r"going with",
            r"agreed to",
            r"we(?:'ll| will) (?:use|go with)",
        ),
    ),
    (
        "constraint",
        re.compile(
            r"\b(?:must(?:\s+not)?|mustn't|shall(?:\s+not)?|hard (?:limit|rule|constraint|cap)|"
            r"constraints?|requirements?|non-negotiable|no more than|at most|at least|"
            r"forbidden|prohibited|not allowed|(?:is|are) required|limited to|capped at)\b"
            r"|^\s*(?:never|always|do not|don't)\b",
            re.I,
        ),
    ),
    (
        "preference",
        re.compile(
            r"\bprefer(?:s|red|ring|ence|ences|ably)?\b|\b(?:would|i'd|we'd)\s+rather\b", re.I
        ),
    ),
    (
        "principle",
        _rx(
            r"principles?",
            r"tenets?",
            r"philosophy",
            r"rule of thumb",
            r"heuristics?",
            r"axioms?",
            r"mantra",
            r"doctrine",
            r"(?:i|we) believe in",
        ),
    ),
    (
        "idea",
        re.compile(
            r"^\s*ideas?\s*:|\b(?<!no )ideas?\b|\bwhat if (?:we|i)\b|\bbrainstorm\w*"
            r"|\bmaybe (?:we|i) (?:could|should)\b",
            re.I,
        ),
    ),
)
_NARRATIVE = re.compile(
    r"\b(?:i|we)\s+(?:\w+ly\s+)?(?:sat|went|walked|drove|was|were|had|saw|met|told|said|"
    r"called|got|felt|remembered|recalled|spent|came|left|ran|talked|heard|cried|woke|"
    r"realized|realised|stayed|stood|tried)\b"
    r"|\b(?:yesterday|last (?:night|week|month|year)|this morning|that day|years ago|back when|"
    r"afterwards)\b",
    re.I,
)
_CLAIM_ROLES: dict[str, EpistemicRole] = {
    "decision": "decision",
    "preference": "preference",
    "goal": "goal",
    "rule": "constraint",
}


# Skip the priority scans when no role has a cue. Keep word stems for inflections.
_ROLE_GATE = re.compile(
    r"\b(?:goal|objective|okr|north star|aim|decid|decision|chos|opted|settled|went|going|"
    r"agreed|we\b|must|shall|hard|constraint|require|non-negotiable|no more than|at most|"
    r"at least|forbidden|prohibited|not allowed|limited to|capped at|never|always|do not|"
    r"don't|prefer|rather|principle|tenet|philosophy|rule of thumb|heuristic|axiom|mantra|"
    r"doctrine|i\b|idea|what if|brainstorm|maybe|yesterday|last|this morning|that day|"
    r"years ago|back when|afterwards)"
)


def _role(
    text: str,
    claim_kind: str | None,
    *,
    text_lower: str | None = None,
    is_ascii: bool | None = None,
) -> EpistemicRole:
    ascii_flag = text.isascii() if is_ascii is None else is_ascii
    if ascii_flag and not _ROLE_GATE.search(text.lower() if text_lower is None else text_lower):
        return _CLAIM_ROLES.get((claim_kind or "").strip().casefold(), "reference")
    for role, pattern in _ROLE_CUES:
        if pattern.search(text):
            return role
    if claim_kind is not None:
        return _CLAIM_ROLES.get(claim_kind.strip().casefold(), "reference")
    return "narrative_episode" if _NARRATIVE.search(text) else "reference"


# Facet 3: psych shield -------------------------------------------------------------------

_PSYCH_STRONG = re.compile(
    r"\b(?:anxiety|anxious|burn(?:ed|t)?[- ]?out|self[- ]sabotag\w*|trauma\w*|triggered|"
    r"imposter syndrome|impostor syndrome|depress(?:ion|ed|ive)|(?<!kernel )panic\w*|"
    r"shame\w*|resent(?:ment|ful)?|attachment style|coping mechanisms?|coping loop|"
    r"therapists?|counsell?ors?|counsell?ing|therapy|childhood|my insecurit(?:y|ies)|"
    r"spiral(?:s|ed|ing|led|ling)?|emotional(?:ly)? (?:breakdown|abuse|wreck)|diagnos(?:is|ed)|"
    r"suicid\w*|self[- ]harm\w*|breakdown)\b",
    re.I,
)
_FIRST_PERSON_AFFECT = re.compile(
    r"\bi(?:'m| am)?\s+(?:feel|felt|feeling)\s+(?:so|really|very|totally|completely|utterly|"
    r"deeply|like|worthless|hopeless|empty|lost|stuck|alone|broken|numb|useless|ashamed|"
    r"guilty|small|stupid)\b"
    r"|\bi(?:'m| am)\s+(?:so\s+|really\s+|just\s+)?(?:terrified|scared|afraid|devastated|"
    r"miserable|exhausted|overwhelmed|heartbroken|hopeless|worthless|broken|lost|a mess)\b"
    r"|\bi\s+(?:always|keep|constantly)\s+(?:sabotag\w*|ruin\w*|mess(?:ing)? up|fail\w*|"
    r"screw(?:ing)? up|giv(?:e|ing) up|spiral\w*)"
    r"|\bi\s+hate\s+myself\b|\bi\s+can'?t\s+(?:stop|cope|handle|breathe)\b"
    r"|\b(?:makes?|made|making)\s+me\s+feel\b",
    re.I,
)
_PSYCH_MODERATE = re.compile(
    r"\b(?:frustrat\w*|stress(?:ed|ful)?(?!\s*test)|overwhelm\w*|angry|anger|upset|"
    r"exhausted|lonely|loneliness|sad|sadness|hurt|annoyed|venting|rant(?:ing)?|cried|"
    r"crying|worried|nervous|scared|afraid|fed up|pissed|furious|miserable|heartbroken|"
    r"grie(?:f|ving)|jealous\w*|guilt\w*|argument with|argued with|fight with|fought with|"
    r"tension with|toxic|insecure)\b",
    re.I,
)


_PSYCH_GATE = re.compile(
    "|".join(p.pattern for p in (_PSYCH_STRONG, _FIRST_PERSON_AFFECT, _PSYCH_MODERATE)), re.I
)


_ASCII_PSYCH_GATE = re.compile(_PSYCH_GATE.pattern)


def _psych(
    text: str,
    rules: _DocumentRules,
    *,
    text_lower: str | None = None,
    is_ascii: bool | None = None,
) -> PsychShield:
    if rules.psych_terms:
        folded = text.casefold()
        if any(term in folded for term in rules.psych_terms):
            return "BLOCKED"
    ascii_flag = text.isascii() if is_ascii is None else is_ascii
    if not (
        _ASCII_PSYCH_GATE.search(text.lower() if text_lower is None else text_lower)
        if ascii_flag
        else _PSYCH_GATE.search(text)
    ):
        return "NONE"
    if _PSYCH_STRONG.search(text):
        return "BLOCKED"
    affect = _FIRST_PERSON_AFFECT.finditer(text)
    if next(affect, None) and next(affect, None):
        return "BLOCKED"
    return "ELEVATED"


# Public API ------------------------------------------------------------------------------


def _normalize_text(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def classify_atom(
    text: str,
    *,
    relpath: str,
    layer: str,
    policy: SafePullPolicy,
    claim_kind: str | None = None,
    sibling_psych_blocked: bool = False,
) -> AtomClassification:
    """Classify one atom. ``layer`` is accepted for interface stability; no rule uses it yet."""
    del layer
    return _classify(text, _document_rules(relpath, policy), claim_kind, sibling_psych_blocked)


def _classify(
    text: str, rules: _DocumentRules, claim_kind: str | None, sibling_psych_blocked: bool = False
) -> AtomClassification:
    is_ascii = text.isascii()
    normalized = text if is_ascii else _normalize_text(text)
    lower = normalized.lower() if is_ascii else None
    domain = _domain(normalized, rules, text_lower=lower, is_ascii=is_ascii)
    role = _role(normalized, claim_kind, text_lower=lower, is_ascii=is_ascii)
    shield = _psych(normalized, rules, text_lower=lower, is_ascii=is_ascii)
    if shield == "NONE" and sibling_psych_blocked and role not in POSITIVE_EPISTEMIC_ROLES:
        shield = "ELEVATED"
    qid = assess_qid(text, compartment=domain)
    return AtomClassification(domain, role, shield, qid.risk, qid.tags)


def classify_document_atoms(
    atoms: Sequence[RawAtom],
    *,
    doc_text: str,
    doc_title: str,
    relpath: str,
    layer: str,
    policy: SafePullPolicy,
) -> list[AtomClassification]:
    """Classify atoms individually, then apply sibling psych and document sensitivity priors."""
    rules = _document_rules(relpath, policy)
    first = [_classify(atom.text, rules, atom.claim_kind) for atom in atoms]
    blocked_groups = {
        atom.paragraph_group
        for atom, result in zip(atoms, first, strict=True)
        if result.psych_shield == "BLOCKED"
    }
    prior = _document_prior(_normalize_text(f"{doc_title}\n{doc_text}"), rules)

    results: list[AtomClassification] = []
    for atom, result in zip(atoms, first, strict=True):
        if (
            atom.paragraph_group in blocked_groups
            and result.psych_shield == "NONE"
            and result.epistemic_role not in POSITIVE_EPISTEMIC_ROLES
        ):
            result = replace(result, psych_shield="ELEVATED")
        if prior is not None and result.domain_compartment in ("work", "unclassified"):
            qid = assess_qid(atom.text, compartment=prior)
            result = replace(
                result, domain_compartment=prior, qid_risk=qid.risk, qid_tags=qid.tags
            )
        results.append(result)
    return results
