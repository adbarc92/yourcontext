"""Shared SafePull engine behind the MCP tools and the `pull` CLI.

Every emitted atom passes the same gates: compartment, psych shield, epistemic filter,
scrub + coarsen, post-scrub QID reassessment and the session QID budget. Output never carries
titles, filenames, paths, raw queries or the compartment of a refused handle.
"""

from __future__ import annotations

import hashlib
import re
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType

import httpx

from yourcontext import index as search_index
from yourcontext.config import load_config
from yourcontext.embeddings import DEFAULT_BASE_URL, LocalEmbeddingClient
from yourcontext.llm import LlmClientError
from yourcontext.privacy_firewall import ALIAS_MAP_FILENAME, AliasMap, PrivacyFirewall, hash_query
from yourcontext.vault import resolve_existing_vault_paths

from .classifier import LOCKED_COMPARTMENTS
from .config import SafePullPolicy, load_safe_pull_policy
from .distill import PreCleansedAtom, distill_atoms
from .qid import QidRisk, SessionQidBudget, assess_qid, coarsen_text
from .subspace import combine_orthonormal_bases, cosine_in_nullspace

_POLICY_FILENAME = "safe-pull.toml"
_HANDLE_RE = re.compile(r"^UNIT-[0-9a-f]{8}$")
_CANDIDATE_LIMIT = 40
_PREVIEW_CHARS = 220
_NOT_PERMITTED = "handle_not_permitted"
_MODES = frozenset({"auto", "scrubbed", "distill"})
_RRF_K = 60
# RRF alone ties a lexically strong distractor with a semantically strong clean atom, so the
# nullspace cosine itself is added on top; at 0.05 it outweighs any rank difference in RRF.
_NULLSPACE_WEIGHT = 0.05
_QUERY_EMBED_TIMEOUT_S = 10.0

FileKey = bytes | None


@dataclass(frozen=True)
class SafePullResult:
    text: str
    handles: list[str]
    withheld: dict[str, int]
    bytes_out: int
    qid_points_used: int
    qid_points_remaining: int
    layer2_used: bool = False
    layer3_used: bool = False
    error: str | None = None


@dataclass
class _Passed:
    atom: search_index.IndexedAtomRow
    text: str
    risk: QidRisk
    redactions: dict[str, int]
    alias_hits: int


@dataclass
class _Tally:
    withheld: dict[str, int] = field(default_factory=dict)
    redactions: dict[str, int] = field(default_factory=dict)
    alias_hits: int = 0

    def withhold(self, reason: str) -> None:
        self.withheld[reason] = self.withheld.get(reason, 0) + 1

    def absorb(self, passed: _Passed) -> None:
        for key, value in passed.redactions.items():
            self.redactions[key] = self.redactions.get(key, 0) + value
        self.alias_hits += passed.alias_hits


@dataclass
class _FetchState:
    clamped: list[str]
    lines: list[str]
    emitted: list[str]
    tally: _Tally
    items: list[_Passed]


def _file_key(path: Path) -> FileKey:
    try:
        return hashlib.sha256(path.read_bytes()).digest()
    except FileNotFoundError:
        return None


def _locked_reason(compartment: str) -> str:
    return "unclassified" if compartment == "unclassified" else f"locked_{compartment}"


def _period(month_str: str, compartment: str) -> str:
    if not month_str:
        return "undated"
    if compartment == "work" or len(month_str) < 7:
        return month_str
    month = int(month_str[5:7]) if month_str[5:7].isdigit() else 0
    return f"{month_str[:4]}-Q{(month - 1) // 3 + 1}" if 1 <= month <= 12 else month_str[:4]


def _preview(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= _PREVIEW_CHARS:
        return collapsed
    return collapsed[: _PREVIEW_CHARS - 3].rstrip() + "..."


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _cap_bytes(text: str, max_bytes: int) -> str:
    """Hard UTF-8 cap: drop whole trailing lines first, then cut bytes."""
    if _nbytes(text) <= max_bytes:
        return text
    lines = text.split("\n")
    while len(lines) > 1 and _nbytes("\n".join(lines)) > max_bytes:
        lines.pop()
    out = "\n".join(lines)
    if _nbytes(out) > max_bytes:
        out = out.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return out


def _clean_handles(handles: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(h).strip() for h in handles if str(h).strip()))


def _atom_header(item: _Passed) -> str:
    atom = item.atom
    return (
        f"[{atom.handle}] {_period(atom.month_str, atom.domain_compartment)} "
        f"{atom.layer}:{atom.tier} {atom.domain_compartment} {atom.epistemic_role} "
        f"qid:{item.risk}"
    )


class SafePullEngine:
    """Gate, scrub and budget atoms from the local SQLite atom index."""

    def __init__(self, vault_dir: Path, *, read_only_audit: bool = False) -> None:
        self.vault_dir = vault_dir.resolve()
        self.read_only_audit = read_only_audit
        meta_dir = resolve_existing_vault_paths(self.vault_dir).meta_dir
        self._alias_path = meta_dir / ALIAS_MAP_FILENAME
        self._policy_path = meta_dir / _POLICY_FILENAME
        self._alias_key: FileKey = _file_key(self._alias_path)
        self._alias_map = AliasMap.load(self.vault_dir)
        self._policy_key: FileKey = _file_key(self._policy_path)
        self._policy = load_safe_pull_policy(self.vault_dir)
        self._firewall = PrivacyFirewall(alias_map=self._alias_map)
        self._budget = SessionQidBudget(self.vault_dir, read_only=read_only_audit)
        self._index = search_index.SearchIndex(self.vault_dir)
        weakref.finalize(self, self._index.close)

    def __enter__(self) -> SafePullEngine:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def policy(self) -> SafePullPolicy:
        return self._policy

    def close(self) -> None:
        self._index.close()

    # Setup ---------------------------------------------------------------------------------

    def _prepare(self) -> None:
        alias_key = _file_key(self._alias_path)
        if alias_key != self._alias_key:
            self._alias_map = AliasMap.load(self.vault_dir)
            self._firewall = PrivacyFirewall(alias_map=self._alias_map)
            self._alias_key = alias_key
        policy_key = _file_key(self._policy_path)
        if policy_key != self._policy_key:
            self._policy = load_safe_pull_policy(self.vault_dir)
            self._policy_key = policy_key
        policy_hash = policy_key.hex() if policy_key is not None else "default"
        self._index.sync(policy_hash=policy_hash)

    # Layer 2 -------------------------------------------------------------------------------

    def _layer2_reason(self, atom: search_index.IndexedAtomRow) -> str | None:
        """Subspace gate: a high psych/bio projection acts as BLOCKED shield / HIGH QID."""
        l2 = self._policy.layer2_subspace
        if not l2.enabled:
            return None
        if atom.psych_proj_score >= l2.psych_reject_threshold:
            return "psych_shield"
        if atom.bio_proj_score >= l2.bio_reject_threshold:
            return "qid_risk"
        return None

    def _layer2_active(self) -> bool:
        if not self._policy.layer2_subspace.enabled:
            return False
        model_id, _ = self._index.load_subspace_bases()
        return model_id is not None

    def _embed_query(self, query: str, model_id: str) -> list[float] | None:
        """Embed via the loopback `[llm].base_url`; None when offline or misconfigured."""
        try:
            config_path = resolve_existing_vault_paths(self.vault_dir).config_path
            base_url = (
                load_config(config_path).llm.base_url
                if config_path.is_file()
                else DEFAULT_BASE_URL
            )
            with LocalEmbeddingClient(
                base_url=base_url, model=model_id, timeout_seconds=_QUERY_EMBED_TIMEOUT_S
            ) as client:
                vecs = client.embed_texts([query], batch_size=1)
        except (LlmClientError, httpx.HTTPError, OSError, ValueError):
            return None
        return list(vecs[0]) if vecs and vecs[0] else None

    def _layer2_rank(
        self,
        query: str,
        lexical: Sequence[search_index.IndexedAtomRow],
        *,
        target: str,
        epistemic: Sequence[str] | None,
    ) -> list[search_index.IndexedAtomRow] | None:
        """Fuse lexical and nullspace-semantic ranks. None means fall back to Layer 1 order."""
        model_id, bases = self._index.load_subspace_bases()
        if model_id is None:
            return None
        query_vec = self._embed_query(query, model_id)
        if query_vec is None:
            return None
        forbid = combine_orthonormal_bases(bases.get("psych", ()), bases.get("bio", ()))
        try:
            semantic = self._index.search_atoms_semantic(
                query_vec,
                model_id=model_id,
                forbid_basis=forbid,
                compartment=target,
                epistemic=epistemic,
                limit=_CANDIDATE_LIMIT,
            )
            lex_vecs = self._index.get_atom_embeddings([a.id for a in lexical], model_id)
            rows = {a.id: a for a in lexical}
            cosine: dict[int, float] = {}
            for atom in lexical:
                emb = lex_vecs.get(atom.id)
                if emb is not None and len(emb[0]) == len(query_vec):
                    cosine[atom.id] = cosine_in_nullspace(query_vec, emb[0], forbid)
        except ValueError:
            return None  # Dimension mismatch between prototypes and vectors.
        for atom, score in semantic:
            if score > 0.0:
                rows.setdefault(atom.id, atom)
                cosine[atom.id] = score

        positive = [atom_id for atom_id, s in cosine.items() if s > 0.0]
        sem_order = sorted(positive, key=lambda i: (-cosine[i], i))
        sem_rank = {atom_id: n + 1 for n, atom_id in enumerate(sem_order)}
        lex_rank = {atom.id: n + 1 for n, atom in enumerate(lexical)}

        def fused(atom_id: int) -> float:
            score = _NULLSPACE_WEIGHT * max(0.0, cosine.get(atom_id, 0.0))
            if atom_id in lex_rank:
                score += 1.0 / (_RRF_K + lex_rank[atom_id])
            if atom_id in sem_rank:
                score += 1.0 / (_RRF_K + sem_rank[atom_id])
            return score

        unranked = len(lex_rank) + 1
        order = sorted(rows, key=lambda i: (-fused(i), lex_rank.get(i, unranked), i))
        return [rows[i] for i in order]

    # Gates ---------------------------------------------------------------------------------

    def _evaluate(
        self,
        atom: search_index.IndexedAtomRow,
        target: str,
        tally: _Tally,
        *,
        epistemic: Sequence[str] | None,
        max_bytes: int,
    ) -> _Passed | None:
        """Run every gate except the session budget. Withholds are tallied by reason."""
        comp = atom.domain_compartment
        if comp == "secret_tainted":
            tally.withhold("secret_tainted")
            return None
        if (l2_reason := self._layer2_reason(atom)) is not None:
            tally.withhold(l2_reason)
            return None
        if comp != target:
            tally.withhold(_locked_reason(comp))
            return None
        if atom.psych_shield != "NONE":
            tally.withhold("psych_shield")
            return None
        if epistemic and atom.epistemic_role not in epistemic:
            return None  # A filter, not a privacy withhold.

        aliased, alias_hits = self._alias_map.pseudonymize(atom.text)
        coarse = coarsen_text(
            aliased,
            compartment=comp,
            strict_amount_redaction=self._policy.budgets.strict_amount_redaction,
        )
        scrubbed = self._firewall.scrub(coarse, max_bytes=max_bytes)
        post = assess_qid(scrubbed.scrubbed_text, compartment=comp)
        if post.risk == "HIGH":
            tally.withhold("qid_risk")
            return None
        # A static HIGH that aliasing/coarsening resolved still counts as a fingerprint cue.
        risk: QidRisk = "LOW" if atom.qid_risk in ("HIGH", "LOW") else post.risk
        return _Passed(
            atom=atom,
            text=scrubbed.scrubbed_text,
            risk=risk,
            redactions=dict(scrubbed.redaction_counts),
            alias_hits=alias_hits + scrubbed.alias_hits,
        )

    def _charge(self, item: _Passed) -> bool:
        if item.risk != "LOW":
            return True
        permitted, _ = self._budget.charge_handles(
            [(item.atom.handle, "LOW")],
            max_points=self._policy.budgets.max_qid_points_per_session,
        )
        return item.atom.handle in permitted

    # Output --------------------------------------------------------------------------------

    def _footer(self, withheld: dict[str, int], *, points: tuple[int, int] | None = None) -> str:
        parts = " ".join(f"{k}={v}" for k, v in sorted(withheld.items()) if v > 0)
        used, remaining = self._points() if points is None else points
        return f"withheld: {parts or 'none'}\nqid_points: {used} used, {remaining} remaining"

    def _points(self) -> tuple[int, int]:
        cap = self._policy.budgets.max_qid_points_per_session
        used = self._budget.points_used
        return used, max(0, cap - used)

    def _finish(
        self,
        *,
        tool: str,
        audit_key: str,
        lines: list[str],
        handles: list[str],
        tally: _Tally,
        max_bytes: int,
        error: str | None = None,
        layer2_used: bool = False,
        layer3_used: bool = False,
    ) -> SafePullResult:
        text = _cap_bytes("\n".join([*lines, self._footer(tally.withheld)]), max_bytes)
        kept = [h for h in dict.fromkeys(handles) if f"[{h}]" in text]
        used, remaining = self._points()
        bytes_out = _nbytes(text)
        if not self.read_only_audit:
            redactions = dict(tally.redactions)
            for reason, count in tally.withheld.items():
                redactions[f"withheld_{reason}"] = count
            PrivacyFirewall.audit_log(
                self.vault_dir,
                tool=tool,
                query_hash=hash_query(audit_key),
                bytes_out=bytes_out,
                redactions=redactions,
                alias_hits=tally.alias_hits,
            )
        return SafePullResult(
            text=text,
            handles=kept,
            withheld=dict(tally.withheld),
            bytes_out=bytes_out,
            qid_points_used=used,
            qid_points_remaining=remaining,
            layer2_used=layer2_used,
            layer3_used=layer3_used,
            error=error,
        )

    def _error(self, tool: str, audit_key: str, error: str, max_bytes: int) -> SafePullResult:
        return self._finish(
            tool=tool,
            audit_key=audit_key,
            lines=[f"error: {error}"],
            handles=[],
            tally=_Tally(),
            max_bytes=max_bytes,
            error=error,
        )

    # Search --------------------------------------------------------------------------------

    def _search(
        self,
        *,
        tool: str,
        target: str,
        query: str,
        epistemic: Sequence[str] | None,
        max_results: int,
        max_bytes: int,
    ) -> SafePullResult:
        tally = _Tally()
        epi = [e for e in (epistemic or []) if e] or None
        # Withheld counts come from the unfiltered candidate set; target rows are judged below.
        candidates = self._index.search_atoms(query, limit=_CANDIDATE_LIMIT)
        filtered = False
        for atom in candidates:
            if atom.domain_compartment != target:
                self._evaluate(atom, target, tally, epistemic=epi, max_bytes=max_bytes)
                filtered = True
            elif epi and atom.epistemic_role not in epi:
                filtered = True
        if filtered:
            candidates = self._index.search_atoms(
                query, limit=_CANDIDATE_LIMIT, compartment=target, epistemic=epi
            )
        layer2_used = False
        if self._policy.layer2_subspace.enabled:
            ranked = self._layer2_rank(query, candidates, target=target, epistemic=epi)
            if ranked is not None:
                candidates, layer2_used = ranked, True

        lines: list[str] = []
        handles: list[str] = []
        points = self._points()
        for atom in candidates:
            if len(handles) >= max(0, max_results):
                break
            item = self._evaluate(atom, target, tally, epistemic=epi, max_bytes=max_bytes)
            if item is None:
                continue
            entry = [_atom_header(item), f"  {_preview(item.text)}"]
            projected = "\n".join([*lines, *entry, self._footer(tally.withheld, points=points)])
            if _nbytes(projected) > max_bytes:
                break
            charged = self._charge(item)
            if item.risk == "LOW":
                points = self._points()
            if not charged:
                tally.withhold("qid_budget")
                continue
            tally.absorb(item)
            lines.extend(entry)
            handles.append(atom.handle)

        head = f"{tool}: {len(handles)} result(s)"
        return self._finish(
            tool=tool,
            audit_key=query,
            lines=[head, *lines],
            handles=handles,
            tally=tally,
            max_bytes=max_bytes,
            layer2_used=layer2_used,
        )

    def search_work(
        self,
        query: str,
        *,
        epistemic: Sequence[str] | None = None,
        max_results: int = 6,
        max_bytes: int = 2500,
    ) -> SafePullResult:
        self._prepare()
        cap = max(1, min(max_bytes, self._policy.budgets.max_search_bytes))
        return self._search(
            tool="search_work",
            target="work",
            query=query,
            epistemic=epistemic,
            max_results=max_results,
            max_bytes=cap,
        )

    def search_facet(
        self,
        compartment: str,
        query: str,
        *,
        epistemic: Sequence[str] | None = None,
        max_results: int = 5,
        max_bytes: int = 2500,
    ) -> SafePullResult:
        self._prepare()
        cap = max(1, min(max_bytes, self._policy.budgets.max_sensitive_bytes))
        if compartment not in LOCKED_COMPARTMENTS:
            return self._error("search_facet", query, "invalid_compartment", cap)
        return self._search(
            tool="search_facet",
            target=compartment,
            query=query,
            epistemic=epistemic,
            max_results=max_results,
            max_bytes=cap,
        )

    # Fetch ---------------------------------------------------------------------------------

    def _fetch(
        self,
        *,
        tool: str,
        target: str,
        handles: Sequence[str],
        epistemic: Sequence[str] | None,
        max_bytes: int,
        expand_siblings: bool,
    ) -> SafePullResult:
        state = self._gate_fetch(
            tool=tool,
            target=target,
            handles=handles,
            epistemic=epistemic,
            max_bytes=max_bytes,
            expand_siblings=expand_siblings,
        )
        return self._finish_fetch(tool, state, max_bytes)

    def _finish_fetch(self, tool: str, state: _FetchState, max_bytes: int) -> SafePullResult:
        return self._finish(
            tool=tool,
            audit_key=",".join(state.clamped),
            lines=state.lines,
            handles=state.emitted,
            tally=state.tally,
            max_bytes=max_bytes,
            layer2_used=self._layer2_active(),
        )

    def _gate_fetch(
        self,
        *,
        tool: str,
        target: str,
        handles: Sequence[str],
        epistemic: Sequence[str] | None,
        max_bytes: int,
        expand_siblings: bool,
    ) -> _FetchState:
        """Gate and charge requested handles; `items` keeps the primary permitted atoms."""
        requested = _clean_handles(handles)
        limit = self._policy.budgets.max_handles_per_fetch
        clamped, dropped = requested[:limit], len(requested) - min(len(requested), limit)
        rows = self._index.fetch_atoms_by_handles([h for h in clamped if _HANDLE_RE.match(h)])
        epi = [e for e in (epistemic or []) if e] or None

        tally = _Tally()
        lines: list[str] = [f"{tool}: {len(clamped)} handle(s)"]
        if dropped:
            lines.append(f"handles_over_limit: {dropped}")
        emitted: list[str] = []
        items: list[_Passed] = []
        seen_units: set[int] = set()

        points_box = [self._points()]

        def refresh_points() -> None:
            points_box[0] = self._points()

        def fits(block: list[str]) -> bool:
            projected = "\n".join(
                [*lines, *block, self._footer(tally.withheld, points=points_box[0])]
            )
            return _nbytes(projected) <= max_bytes

        for handle in clamped:
            if handle in emitted:
                continue  # Already returned as a sibling of an earlier handle.
            label = handle if _HANDLE_RE.match(handle) else "UNIT-?"
            notice = [f"[{label}] {_NOT_PERMITTED}"]
            atom = rows.get(handle)
            # Scratch tally: a refused handle must never reveal why it was refused.
            item = (
                self._evaluate(atom, target, _Tally(), epistemic=epi, max_bytes=max_bytes)
                if atom is not None
                else None
            )
            charged = self._charge(item) if item is not None else False
            if item is not None and item.risk == "LOW":
                refresh_points()
            if item is None or not charged:
                tally.withhold(_NOT_PERMITTED)
                if fits(notice):
                    lines.extend(notice)
                continue

            block = [_atom_header(item), item.text]
            if not fits(block):
                tally.withhold("byte_budget")
                continue
            tally.absorb(item)
            lines.extend(block)
            emitted.append(handle)
            items.append(item)

            if item.atom.unit_rowid in seen_units:
                continue
            seen_units.add(item.atom.unit_rowid)
            siblings = self._index.get_sibling_atoms(item.atom.unit_rowid, exclude_handle=handle)
            if expand_siblings:
                self._expand_siblings(
                    item,
                    siblings,
                    target,
                    tally,
                    lines,
                    emitted,
                    fits,
                    refresh_points=refresh_points,
                )
            else:
                for sib in siblings:
                    if sib.domain_compartment == "secret_tainted":
                        tally.withhold("secret_tainted")
                    elif (l2_reason := self._layer2_reason(sib)) is not None:
                        tally.withhold(l2_reason)
                    elif sib.psych_shield != "NONE":
                        tally.withhold("psych_shield")
                    elif sib.qid_risk == "HIGH":
                        tally.withhold("qid_risk")

        return _FetchState(
            clamped=clamped, lines=lines, emitted=emitted, tally=tally, items=items
        )

    def _expand_siblings(
        self,
        item: _Passed,
        siblings: Sequence[search_index.IndexedAtomRow],
        target: str,
        tally: _Tally,
        lines: list[str],
        emitted: list[str],
        fits: Callable[[list[str]], bool],
        *,
        refresh_points: Callable[[], None] | None = None,
    ) -> None:
        for sib in siblings:
            if sib.handle in emitted:
                continue
            passed = self._evaluate(sib, target, tally, epistemic=None, max_bytes=_PREVIEW_CHARS)
            if passed is None or abs(sib.atom_idx - item.atom.atom_idx) > 1:
                continue  # Only immediate clean neighbours add context.
            block = [f"  + [{sib.handle}] qid:{passed.risk} {passed.text}"]
            if not fits(block):
                continue
            charged = self._charge(passed)
            if passed.risk == "LOW" and refresh_points is not None:
                refresh_points()
            if not charged:
                tally.withhold("qid_budget")
                continue
            tally.absorb(passed)
            lines.extend(block)
            emitted.append(sib.handle)

    def fetch_work(self, handles: Sequence[str], *, max_bytes: int = 5000) -> SafePullResult:
        self._prepare()
        cap = max(1, min(max_bytes, self._policy.budgets.max_fetch_bytes))
        return self._fetch(
            tool="fetch_work",
            target="work",
            handles=handles,
            epistemic=None,
            max_bytes=cap,
            expand_siblings=True,
        )

    def fetch_facet(
        self,
        compartment: str,
        handles: Sequence[str],
        *,
        query: str | None = None,
        epistemic: Sequence[str] | None = None,
        mode: str = "auto",
        max_bytes: int = 3000,
    ) -> SafePullResult:
        self._prepare()
        cap = max(1, min(max_bytes, self._policy.budgets.max_sensitive_bytes))
        audit_key = ",".join(_clean_handles(handles))
        if compartment not in LOCKED_COMPARTMENTS:
            return self._error("fetch_facet", audit_key, "invalid_compartment", cap)
        if mode not in _MODES:
            return self._error("fetch_facet", audit_key, "invalid_mode", cap)
        distill = self._policy.layer3_distill
        if mode == "scrubbed" and distill.enabled and not distill.allow_scrubbed_fallback:
            return self._error("fetch_facet", audit_key, "distillation_required_by_policy", cap)
        state = self._gate_fetch(
            tool="fetch_facet",
            target=compartment,
            handles=handles,
            epistemic=epistemic,
            max_bytes=cap,
            expand_siblings=False,
        )
        wants_distill = mode == "distill" or (mode == "auto" and distill.enabled)
        if not wants_distill:
            return self._finish_fetch("fetch_facet", state, cap)

        # Only atoms that already passed every Layer 1/2 gate, aliasing, coarsening and the
        # QID budget reach the local model; the distiller re-verifies its own output.
        pre_cleansed = [
            PreCleansedAtom(
                handle=item.atom.handle,
                month=_period(item.atom.month_str, item.atom.domain_compartment),
                epistemic_role=item.atom.epistemic_role,
                text=item.text,
            )
            for item in state.items
        ]
        epi = [e for e in (epistemic or []) if e] or None
        distilled = distill_atoms(
            pre_cleansed,
            vault_dir=self.vault_dir,
            compartment=compartment,
            query=query,
            epistemic=epi,
            policy=self._policy,
            alias_map=self._alias_map,
            firewall=self._firewall,
        )
        if distilled.error is None:
            tally = state.tally
            if distilled.omitted_by_post_verifier > 0:
                tally.withheld["post_verifier"] = (
                    tally.withheld.get("post_verifier", 0) + distilled.omitted_by_post_verifier
                )
            return self._finish(
                tool="fetch_facet",
                audit_key=",".join(state.clamped),
                lines=[
                    f"fetch_facet: {len(state.clamped)} handle(s) distilled",
                    distilled.text or "no distilled evidence",
                ],
                handles=state.emitted,
                tally=tally,
                max_bytes=cap,
                layer2_used=self._layer2_active(),
                layer3_used=True,
            )
        if distill.allow_scrubbed_fallback and mode != "distill":
            return self._finish_fetch("fetch_facet", state, cap)
        return self._error("fetch_facet", audit_key, "local_llm_unavailable", cap)

    # Topics --------------------------------------------------------------------------------

    def list_work_topics(self) -> SafePullResult:
        self._prepare()
        cap = self._policy.budgets.max_search_bytes
        tally = _Tally()
        comps = self._index.get_compartment_counts()
        roles = self._index.get_epistemic_counts(work_only=True)
        lines = [
            "compartments: "
            + (" ".join(f"{k}={v}" for k, v in sorted(comps.items())) or "none"),
            "work epistemic: "
            + (" ".join(f"{k}={v}" for k, v in sorted(roles.items())) or "none"),
            "work topics:",
        ]
        for slug, count in self._index.list_work_context_topics():
            scrubbed = self._firewall.scrub(slug, max_bytes=_PREVIEW_CHARS)
            tally.alias_hits += scrubbed.alias_hits
            lines.append(f"- {scrubbed.scrubbed_text} ({count})")
        return self._finish(
            tool="list_work_topics",
            audit_key="",
            lines=lines,
            handles=[],
            tally=tally,
            max_bytes=cap,
        )
