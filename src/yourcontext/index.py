"""Persistent incremental SQLite FTS5 search index for yourcontext and ctxvault vaults."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import re
import secrets
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, cast

import httpx
from pydantic import BaseModel

from yourcontext.config import load_config
from yourcontext.embeddings import (
    DEFAULT_BASE_URL,
    LocalEmbeddingClient,
    cosine_similarity,
    pack_vector,
    recency_boost,
    unpack_vector,
    vector_view,
)
from yourcontext.export import _parse_slices
from yourcontext.live_sources import LIVE_PREFIX, collect_live_files, load_live_sources
from yourcontext.llm import LlmClientError
from yourcontext.models import Claim, SignalTier
from yourcontext.query.scanner import (
    _CONTEXT_MARKER_LINE_RE,
    DocLayer,
    PoolTotals,
    QueryUnit,
    ScannedClaim,
    ScannedDoc,
    ScanResult,
    UnitLayer,
    _build_query_unit,
    _coerce_signal_tier,
    _coerce_ts_str,
    _crlf_to_lf,
    _fast_parse_claim,
    _passes_date_bounds,
    _resolve_doc_identity,
    _safe_parse_frontmatter,
    _split_chat_turns,
    _split_h2_sections,
)
from yourcontext.query.spec import QueryMatching, QuerySpec, WeightedTerm
from yourcontext.safe_pull.atomizer import (
    RawAtom,
    atomize_claim,
    atomize_unit_text,
    compute_atom_handle,
)
from yourcontext.safe_pull.classifier import classify_atom, classify_document_atoms
from yourcontext.safe_pull.config import SafePullPolicy, load_safe_pull_policy
from yourcontext.safe_pull.subspace import (
    PROTOTYPE_SEEDS,
    build_orthonormal_basis,
    dot_product,
    project_out_subspace,
    subspace_projection_norm,
)
from yourcontext.security import validate_loopback_url
from yourcontext.vault import VaultPaths, resolve_existing_vault_paths

_SCHEMA_VERSION = "2"
_SAFE_PULL_POLICY_FILENAME = "safe-pull.toml"
_MONTH_PREFIX_RE = re.compile(r"^\d{4}-\d{2}")
_HANDLE_ATTEMPTS = 8
_ATOM_SEARCH_MAX_LIMIT = 200
_WITHHELD_TALLY_LIMIT = 40
_STAGED_RERANK_MIN_EMBEDDINGS = 512
_ROUTER_DOC_NAMES: frozenset[str] = frozenset({"router.md", "index.md", "status.md"})
_DEFAULT_ROUTING_PRIORITY = 3
# Terms whose regex matches are always FTS5 matches too: ASCII words, optionally a final prefix.
_FTS_SAFE_TERM_RE = re.compile(r"[A-Za-z0-9]+(?: +[A-Za-z0-9]+)*\*?")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TURN_TS_RE = re.compile(r"\(([^)\n]+)\)\s*$")
_FTS_TOKEN_RE = re.compile(r"(?u)\w+(?:\*)?")
_FTS_RAW_LIMIT_FACTOR = 4
_TITLE_ONLY_EXCERPT_CHARS = 220
_TITLE_ONLY_EXCERPT_SOURCE_CHARS = 2000

# Compact English stopword list stripped from FTS5 queries so natural-language questions only
# match on meaningful tokens.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "what", "did", "we", "about", "the", "a", "an", "is", "are", "was", "were", "be",
        "been", "to", "of", "in", "on", "for", "with", "at", "by", "from", "as", "it",
        "this", "that", "these", "those", "i", "you", "he", "she", "they", "my", "our",
        "your", "do", "does", "have", "has", "had", "can", "could", "would", "should",
        "will", "or", "and", "but", "if", "not", "no", "so", "just", "how", "when",
        "where", "who", "why", "which", "there", "here", "all", "any", "some", "into",
        "out", "up", "down", "over", "under", "again", "then", "than", "too", "very",
    }
)

_DROP_INDEX_SQL = """
BEGIN;
DROP TRIGGER IF EXISTS indexed_units_ai;
DROP TRIGGER IF EXISTS indexed_units_ad;
DROP TRIGGER IF EXISTS indexed_units_au;
DROP TRIGGER IF EXISTS indexed_atoms_ai;
DROP TRIGGER IF EXISTS indexed_atoms_ad;
DROP TRIGGER IF EXISTS indexed_atoms_au;
DROP TABLE IF EXISTS atoms_fts;
DROP TABLE IF EXISTS atom_embeddings;
DROP TABLE IF EXISTS subspace_prototypes;
DROP TABLE IF EXISTS indexed_atoms;
DROP TABLE IF EXISTS units_fts;
DROP TABLE IF EXISTS unit_embeddings;
DROP TABLE IF EXISTS indexed_claims;
DROP TABLE IF EXISTS indexed_units;
DROP TABLE IF EXISTS indexed_files;
DROP TABLE IF EXISTS doc_status;
DROP TABLE IF EXISTS routing_nodes;
DROP TABLE IF EXISTS index_meta;
COMMIT;
"""

# Small enough to settle near-ties without overriding a clearly better lexical match.
_STATUS_MULTIPLIERS: dict[str, float] = {
    "decided": 1.03,
    "active": 1.03,
    "superseded": 0.97,
    "archived": 0.97,
    "closed": 0.97,
}

# Additive side tables: a schema version bump would discard every stored embedding.
_DOC_STATUS_SQL = """
CREATE TABLE IF NOT EXISTS doc_status (
    relpath TEXT PRIMARY KEY,
    status TEXT NOT NULL
);
"""

_ROUTING_NODES_SQL = """
CREATE TABLE IF NOT EXISTS routing_nodes (
    relpath TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    slices_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 3,
    updated_at TEXT NOT NULL DEFAULT '',
    is_router_doc INTEGER NOT NULL DEFAULT 0
);
"""

_SCHEMA_SQL = _DOC_STATUS_SQL + _ROUTING_NODES_SQL + """
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_files (
    relpath TEXT PRIMARY KEY,
    layer TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    doc_id TEXT NOT NULL,
    logical_id TEXT,
    source_type TEXT NOT NULL,
    source_subdir TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    signal_tier TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_units (
    unit_rowid INTEGER PRIMARY KEY,
    relpath TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    unit_idx INTEGER NOT NULL,
    layer TEXT NOT NULL,
    title TEXT NOT NULL,
    role TEXT,
    turn_ts TEXT NOT NULL DEFAULT '',
    heading TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    processed_text TEXT NOT NULL,
    dl INTEGER NOT NULL,
    raw_char_count INTEGER NOT NULL DEFAULT 0,
    code_char_count INTEGER NOT NULL DEFAULT 0,
    has_table INTEGER NOT NULL DEFAULT 0,
    has_list INTEGER NOT NULL DEFAULT 0,
    list_item_count INTEGER NOT NULL DEFAULT 0,
    has_heading INTEGER NOT NULL DEFAULT 0,
    code_heavy INTEGER NOT NULL DEFAULT 0,
    tier TEXT NOT NULL,
    source_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(relpath, doc_id, unit_idx)
);

CREATE TABLE IF NOT EXISTS indexed_claims (
    claim_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    source_archive TEXT NOT NULL,
    subject TEXT NOT NULL,
    kind TEXT NOT NULL,
    statement TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    entities_json TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    confidence REAL NOT NULL,
    unit_rowid INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS unit_embeddings (
    unit_rowid INTEGER PRIMARY KEY,
    model_id TEXT NOT NULL,
    dims INTEGER NOT NULL,
    norm REAL NOT NULL,
    vec BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_atoms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT UNIQUE NOT NULL,
    unit_rowid INTEGER NOT NULL,
    relpath TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    logical_id TEXT,
    layer TEXT NOT NULL,
    tier TEXT NOT NULL,
    source_subdir TEXT NOT NULL,
    month_str TEXT NOT NULL,
    atom_idx INTEGER NOT NULL,
    text TEXT NOT NULL,
    domain_compartment TEXT NOT NULL,
    epistemic_role TEXT NOT NULL,
    psych_shield TEXT NOT NULL,
    qid_risk TEXT NOT NULL,
    qid_tags_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_indexed_atoms_unit ON indexed_atoms(unit_rowid);
CREATE INDEX IF NOT EXISTS idx_indexed_atoms_comp
    ON indexed_atoms(domain_compartment, epistemic_role, psych_shield);

CREATE TABLE IF NOT EXISTS atom_embeddings (
    atom_id INTEGER PRIMARY KEY,
    model_id TEXT NOT NULL,
    dims INTEGER NOT NULL,
    norm REAL NOT NULL,
    vec BLOB NOT NULL,
    psych_proj_score REAL NOT NULL DEFAULT 0.0,
    bio_proj_score REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS subspace_prototypes (
    axis TEXT NOT NULL,
    model_id TEXT NOT NULL,
    vec_idx INTEGER NOT NULL,
    dims INTEGER NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY (axis, model_id, vec_idx)
);

CREATE VIRTUAL TABLE IF NOT EXISTS atoms_fts USING fts5(
    text,
    content='indexed_atoms',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS indexed_atoms_ai AFTER INSERT ON indexed_atoms BEGIN
    INSERT INTO atoms_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS indexed_atoms_ad AFTER DELETE ON indexed_atoms BEGIN
    INSERT INTO atoms_fts(atoms_fts, rowid, text) VALUES ('delete', old.id, old.text);
    DELETE FROM atom_embeddings WHERE atom_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS indexed_atoms_au AFTER UPDATE ON indexed_atoms BEGIN
    INSERT INTO atoms_fts(atoms_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO atoms_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
    title,
    processed_text,
    content='indexed_units',
    content_rowid='unit_rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS indexed_units_ai AFTER INSERT ON indexed_units BEGIN
    INSERT INTO units_fts(rowid, title, processed_text)
    VALUES (new.unit_rowid, new.title, new.processed_text);
END;

CREATE TRIGGER IF NOT EXISTS indexed_units_ad AFTER DELETE ON indexed_units BEGIN
    INSERT INTO units_fts(units_fts, rowid, title, processed_text)
    VALUES ('delete', old.unit_rowid, old.title, old.processed_text);
    DELETE FROM unit_embeddings WHERE unit_rowid = old.unit_rowid;
    DELETE FROM indexed_atoms WHERE unit_rowid = old.unit_rowid;
END;

CREATE TRIGGER IF NOT EXISTS indexed_units_au AFTER UPDATE ON indexed_units BEGIN
    INSERT INTO units_fts(units_fts, rowid, title, processed_text)
    VALUES ('delete', old.unit_rowid, old.title, old.processed_text);
    INSERT INTO units_fts(rowid, title, processed_text)
    VALUES (new.unit_rowid, new.title, new.processed_text);
END;

CREATE INDEX IF NOT EXISTS idx_indexed_units_relpath ON indexed_units(relpath);
CREATE INDEX IF NOT EXISTS idx_indexed_units_layer_tier ON indexed_units(layer, tier);
CREATE INDEX IF NOT EXISTS idx_indexed_files_layer ON indexed_files(layer);
"""


@dataclass(frozen=True)
class IndexSyncStats:
    """Summary metrics returned by `SearchIndex.sync`."""

    files_added: int
    files_updated: int
    files_removed: int
    files_unchanged: int
    units_indexed: int
    claims_indexed: int
    duration_ms: float
    files_indexed: int = 0


@dataclass(frozen=True)
class FastSearchHit:
    """Ranked FTS5 BM25 search hit returned by `SearchIndex.search_fast`."""

    unit_rowid: int
    doc_id: str
    relpath: str
    title: str
    layer: str
    source_type: str
    tier: str
    updated_at: str
    role: str | None
    score: float
    snippet: str
    logical_id: str | None = None


@dataclass(frozen=True)
class IndexedAtomRow:
    """One classified SafePull atom from `indexed_atoms`."""

    id: int
    handle: str
    unit_rowid: int
    relpath: str
    doc_id: str
    logical_id: str | None
    layer: str
    tier: str
    source_subdir: str
    month_str: str
    atom_idx: int
    text: str
    domain_compartment: str
    epistemic_role: str
    psych_shield: str
    qid_risk: str
    qid_tags: tuple[str, ...]
    updated_at: str
    psych_proj_score: float = 0.0
    bio_proj_score: float = 0.0
    score: float = 0.0


_ATOM_SELECT = """
    SELECT a.id, a.handle, a.unit_rowid, a.relpath, a.doc_id, a.logical_id, a.layer, a.tier,
           a.source_subdir, a.month_str, a.atom_idx, a.text, a.domain_compartment,
           a.epistemic_role, a.psych_shield, a.qid_risk, a.qid_tags_json, a.updated_at,
           COALESCE(e.psych_proj_score, 0.0) AS psych_proj_score,
           COALESCE(e.bio_proj_score, 0.0) AS bio_proj_score
"""

_STATUS_MULT_SQL = (
    "CASE COALESCE(ds.status, '') "
    "WHEN 'decided' THEN 1.03 "
    "WHEN 'active' THEN 1.03 "
    "WHEN 'superseded' THEN 0.97 "
    "WHEN 'archived' THEN 0.97 "
    "WHEN 'closed' THEN 0.97 "
    "ELSE 1.0 END"
)


def _safepull_sql(*, has_status: bool) -> str:
    # One FTS5 pass feeding both target candidates and withheld tally. Applying status multipliers
    # before LIMIT prevents demoted docs from crowding active ones out even at limit=1 or 200.
    status_join = "LEFT JOIN doc_status AS ds ON ds.relpath = a.relpath" if has_status else ""
    bm_expr = f"bm25(atoms_fts) * ({_STATUS_MULT_SQL})" if has_status else "bm25(atoms_fts)"
    return f"""
        WITH hits AS MATERIALIZED (
            SELECT a.id, a.updated_at, a.domain_compartment AS comp, a.epistemic_role AS role,
                   {bm_expr} AS bm
            FROM atoms_fts
            JOIN indexed_atoms AS a ON a.id = atoms_fts.rowid
            {status_join}
            WHERE atoms_fts MATCH :expr
        ),
        top_hits AS (
            SELECT id, comp FROM hits
            ORDER BY bm ASC, updated_at DESC, id ASC
            LIMIT :tally_limit
        ),
        target_hits AS (
            SELECT id, bm FROM hits
            WHERE comp = :target
              AND (:any_role OR role IN (SELECT value FROM json_each(:roles)))
            ORDER BY bm ASC, updated_at DESC, id ASC
            LIMIT :target_limit
        )
        SELECT 'total' AS kind, '' AS label, COUNT(*) AS val FROM hits
        UNION ALL
        SELECT 'target', id, -bm FROM target_hits
        UNION ALL
        SELECT 'withheld',
               CASE
                   WHEN t.comp = 'secret_tainted' THEN 'secret_tainted'
                   WHEN :l2 AND COALESCE(e.psych_proj_score, 0.0) >= :psych THEN 'psych_shield'
                   WHEN :l2 AND COALESCE(e.bio_proj_score, 0.0) >= :bio THEN 'qid_risk'
                   WHEN t.comp = 'unclassified' THEN 'unclassified'
                   ELSE 'locked_' || t.comp
               END AS reason,
               COUNT(*)
        FROM top_hits AS t
        LEFT JOIN atom_embeddings AS e ON e.atom_id = t.id
        WHERE t.comp != :target
        GROUP BY reason
    """


_SAFEPULL_SQL_WITH_STATUS = _safepull_sql(has_status=True)
_SAFEPULL_SQL_NO_STATUS = _safepull_sql(has_status=False)

_ATOM_INSERT_SQL = """
    INSERT INTO indexed_atoms (
        handle, unit_rowid, relpath, doc_id, logical_id, layer, tier, source_subdir,
        month_str, atom_idx, text, domain_compartment, epistemic_role, psych_shield,
        qid_risk, qid_tags_json, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _atom_from_row(row: sqlite3.Row, *, score: float = 0.0) -> IndexedAtomRow:
    try:
        raw_tags = json.loads(str(row["qid_tags_json"]))
    except ValueError:
        raw_tags = []
    tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()
    return IndexedAtomRow(
        id=int(row["id"]),
        handle=str(row["handle"]),
        unit_rowid=int(row["unit_rowid"]),
        relpath=str(row["relpath"]),
        doc_id=str(row["doc_id"]),
        logical_id=str(row["logical_id"]) if row["logical_id"] is not None else None,
        layer=str(row["layer"]),
        tier=str(row["tier"]),
        source_subdir=str(row["source_subdir"]),
        month_str=str(row["month_str"]),
        atom_idx=int(row["atom_idx"]),
        text=str(row["text"]),
        domain_compartment=str(row["domain_compartment"]),
        epistemic_role=str(row["epistemic_role"]),
        psych_shield=str(row["psych_shield"]),
        qid_risk=str(row["qid_risk"]),
        qid_tags=tags,
        updated_at=str(row["updated_at"]),
        psych_proj_score=float(row["psych_proj_score"]),
        bio_proj_score=float(row["bio_proj_score"]),
        score=score,
    )


def _month_str(ts: str) -> str:
    return ts[:7] if _MONTH_PREFIX_RE.match(ts) else ""


def _policy_fingerprint(policy_path: Path) -> str:
    try:
        return hashlib.sha256(policy_path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "default"


def _read_meta_value(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row["value"]) if row is not None else None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _has_doc_status(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "doc_status")


def _has_routing_nodes(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "routing_nodes")


def _normalize_status(raw_status: object) -> str:
    return raw_status.strip().lower() if isinstance(raw_status, str) else ""


def _file_name(relpath: str) -> str:
    """Basename of a vault relpath or of the `<rel>` part of `live:<ns>:<rel>`."""
    if relpath.startswith(LIVE_PREFIX):
        relpath = relpath.split(":", 2)[-1]
    return relpath.rsplit("/", 1)[-1]


def _is_routing_path(relpath: str, layer: str) -> bool:
    return layer == "context" or (
        layer == "archive" and _file_name(relpath).lower() in _ROUTER_DOC_NAMES
    )


def _store_routing_node(
    conn: sqlite3.Connection,
    relpath: str,
    meta: dict[str, Any],
    *,
    title: str,
    updated_at: str,
) -> None:
    name = _file_name(relpath)
    raw_priority = meta.get("priority")
    priority = (
        raw_priority
        if isinstance(raw_priority, int)
        and not isinstance(raw_priority, bool)
        and 1 <= raw_priority <= 5
        else _DEFAULT_ROUTING_PRIORITY
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO routing_nodes (
            relpath, slug, title, summary, slices_json, status, priority, updated_at, is_router_doc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            relpath,
            Path(name).stem,
            title,
            " ".join(str(meta.get("summary") or "").split()),
            json.dumps(sorted(_parse_slices(meta.get("slices")))),
            _normalize_status(meta.get("status")),
            priority,
            updated_at,
            1 if name.lower() in _ROUTER_DOC_NAMES else 0,
        ),
    )


def _store_doc_status(conn: sqlite3.Connection, relpath: str, raw_status: object) -> None:
    status = _normalize_status(raw_status)
    if status:
        conn.execute(
            "INSERT OR REPLACE INTO doc_status(relpath, status) VALUES (?, ?)", (relpath, status)
        )
    else:
        conn.execute("DELETE FROM doc_status WHERE relpath = ?", (relpath,))


def _atomize_section(raw_section: str, heading: str) -> list[RawAtom]:
    # Sections never carry frontmatter; a leading `---` rule must not be parsed as YAML.
    text = raw_section
    if text.lstrip("﻿").startswith("---"):
        text = "\n" + text
    return atomize_unit_text(text, heading=heading, keep_code_blocks=True)


def _insert_atom(
    conn: sqlite3.Connection,
    *,
    vault_salt: str,
    doc_key: str,
    unit_idx: int,
    atom_idx: int,
    relpath: str,
    values: tuple[object, ...],
) -> str:
    """Insert one atom, re-deriving the handle on the rare 32-bit handle collision."""
    for attempt in range(_HANDLE_ATTEMPTS):
        key = doc_key if attempt == 0 else f"{doc_key}\x1f{relpath}\x1f{attempt}"
        handle = compute_atom_handle(vault_salt, key, unit_idx, atom_idx)
        try:
            conn.execute(_ATOM_INSERT_SQL, (handle, *values))
        except sqlite3.IntegrityError:
            continue
        return handle
    raise sqlite3.IntegrityError("could not allocate a unique atom handle")


class EmbedStats(BaseModel):
    """Summary metrics returned by `SearchIndex.embed_missing`."""

    model_id: str
    units_embedded: int
    units_skipped: int
    units_total: int
    dims: int
    duration_ms: float


def _make_semantic_snippet(text: str, *, max_chars: int = 220) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _hit_dedupe_key(hit: FastSearchHit) -> tuple[str, str]:
    # Claims are distinct statements that share their source doc_id; never collapse them.
    if hit.layer == "claims":
        return ("claims", str(hit.unit_rowid))
    return (hit.layer, hit.logical_id or hit.doc_id)


def _dedupe_hits(hits: Sequence[FastSearchHit]) -> list[FastSearchHit]:
    """Keep one hit per `logical_id or doc_id` (newest `updated_at`), preserving rank order."""
    winners: dict[tuple[str, str], int] = {}
    for idx, hit in enumerate(hits):
        key = _hit_dedupe_key(hit)
        prev_idx = winners.get(key)
        if prev_idx is None or hit.updated_at > hits[prev_idx].updated_at:
            winners[key] = idx
    keep = set(winners.values())
    return [hit for idx, hit in enumerate(hits) if idx in keep]


def _load_status_multipliers(
    conn: sqlite3.Connection, relpaths: Iterable[str]
) -> dict[str, float]:
    if not _has_doc_status(conn):
        return {}
    return {
        str(row["relpath"]): _STATUS_MULTIPLIERS.get(str(row["status"]), 1.0)
        for row in conn.execute(
            "SELECT relpath, status FROM doc_status "
            "WHERE relpath IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(set(relpaths))),),
        )
    }


def _apply_status_multipliers(
    conn: sqlite3.Connection, hits: list[FastSearchHit]
) -> list[FastSearchHit]:
    """Nudge scores by frontmatter `status`; the stable sort keeps all other ordering."""
    multipliers = _load_status_multipliers(conn, (h.relpath for h in hits)) if hits else {}
    if not multipliers:
        return hits
    scored = [replace(h, score=h.score * multipliers.get(h.relpath, 1.0)) for h in hits]
    scored.sort(key=lambda h: h.score, reverse=True)
    return scored


def _rank_atoms(conn: sqlite3.Connection, atoms: list[IndexedAtomRow]) -> list[IndexedAtomRow]:
    """Apply `status` multipliers and order by `(-score, updated_at DESC, id ASC)`."""
    multipliers = _load_status_multipliers(conn, (a.relpath for a in atoms)) if atoms else {}
    ranked = [
        replace(a, score=a.score * multipliers[a.relpath]) if a.relpath in multipliers else a
        for a in atoms
    ]
    ranked.sort(key=lambda a: a.id)
    ranked.sort(key=lambda a: a.updated_at, reverse=True)
    ranked.sort(key=lambda a: a.score, reverse=True)
    return ranked


def _atom_raw_limit(conn: sqlite3.Connection, limit: int) -> int:
    # Over-fetch so demoted docs cannot crowd active ones out before the multipliers apply.
    return min(limit * 2, _ATOM_SEARCH_MAX_LIMIT) if _has_doc_status(conn) else limit


def _unit_filters(
    *,
    layers: Sequence[str],
    tiers: Sequence[str],
    source_types: Sequence[str] | None,
    since: str | None,
    until: str | None,
) -> tuple[list[str], list[object]]:
    """SQL predicates and parameters scoping `indexed_units AS u`."""
    clauses = [
        f"u.layer IN ({','.join('?' for _ in layers)})",
        f"u.tier IN ({','.join('?' for _ in tiers)})",
    ]
    params: list[object] = [*layers, *tiers]
    if source_types:
        clauses.append(f"u.source_type IN ({','.join('?' for _ in source_types)})")
        params.extend(source_types)
    if since is not None:
        clauses.append("(u.updated_at = '' OR substr(u.updated_at, 1, 10) >= ?)")
        params.append(since)
    if until is not None:
        clauses.append("(u.created_at = '' OR substr(u.created_at, 1, 10) <= ?)")
        params.append(until)
    return clauses, params


def _apply_recency_fallback(
    hits: list[FastSearchHit],
    *,
    limit: int,
    recency_weight: float,
) -> list[FastSearchHit]:
    if not hits:
        return []
    scored: list[FastSearchHit] = []
    for hit in hits:
        boost = recency_boost(hit.updated_at)
        if hit.score > 0.0:
            new_score = hit.score * (1.0 + recency_weight * boost)
        else:
            new_score = hit.score + recency_weight * boost
        scored.append(replace(hit, score=new_score))
    scored.sort(key=lambda h: h.doc_id)
    scored.sort(key=lambda h: h.updated_at, reverse=True)
    scored.sort(key=lambda h: h.score, reverse=True)
    return scored[:limit]


def _connect_index_db(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.row_factory = sqlite3.Row
    return conn


def _read_stored_schema_version(conn: sqlite3.Connection) -> str | None:
    """Return the stored schema version, `""` if `index_meta` lacks one, `None` if no index."""
    table_row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'index_meta'"
    ).fetchone()
    if table_row is None:
        return None
    version_row = conn.execute(
        "SELECT value FROM index_meta WHERE key = 'schema_version'"
    ).fetchone()
    return str(version_row["value"]) if version_row is not None else ""


def _extract_turn_ts(heading: str) -> str:
    if "(" not in heading:
        return ""
    match = _TURN_TS_RE.search(heading)
    return match.group(1).strip() if match is not None else ""


def _is_stopword_token(tok: str) -> bool:
    # Explicit prefix queries (`the*`) are deliberate and never treated as stopwords.
    return not tok.endswith("*") and tok.lower() in _STOPWORDS


def _is_stopword_only_query(query_text: str) -> bool:
    tokens: list[str] = _FTS_TOKEN_RE.findall(query_text)
    return bool(tokens) and all(_is_stopword_token(tok) for tok in tokens)


def _build_fts5_query(
    query_text: str,
    *,
    operator: Literal["AND", "OR"] = "AND",
    strip_stopwords: bool = False,
) -> str | None:
    """Escape arbitrary user text into a safe FTS5 MATCH expression."""
    raw_tokens: list[str] = _FTS_TOKEN_RE.findall(query_text)
    if strip_stopwords:
        raw_tokens = [tok for tok in raw_tokens if not _is_stopword_token(tok)]
    parts: list[str] = []
    for tok in raw_tokens:
        if tok.endswith("*"):
            stem = tok[:-1]
            if stem:
                escaped = stem.replace('"', '""')
                parts.append(f'"{escaped}"*')
        elif tok:
            escaped = tok.replace('"', '""')
            parts.append(f'"{escaped}"')
    if not parts:
        return None
    if operator == "OR" and len(parts) > 1:
        return " OR ".join(parts)
    return " ".join(parts)


def _fts_term_expr(term: WeightedTerm) -> str | None:
    """FTS5 expression matching a superset of the term's regex, or None if none is safe."""
    raw = term.term
    if term.regex or _FTS_SAFE_TERM_RE.fullmatch(raw) is None:
        return None
    phrase = " ".join(raw.removesuffix("*").split())
    return f'"{phrase}"*' if raw.endswith("*") else f'"{phrase}"'


def _build_scan_prefilter(matching: QueryMatching) -> tuple[str, str] | None:
    """`(doc_expr, term_expr)` for `load_scan_from_index`, or None to materialize every doc.

    `doc_expr` finds docs that can match; `term_expr` finds every unit that contributes to the
    document frequency of an anchor or booster.
    """
    if matching.use_regex or matching.case_sensitive:
        return None
    exprs: list[str] = []
    for term in (*matching.anchors, *matching.boosters):
        expr = _fts_term_expr(term)
        if expr is None:
            return None
        exprs.append(expr)
    operator = " AND " if matching.require_all_anchors else " OR "
    return operator.join(exprs[: len(matching.anchors)]), " OR ".join(exprs)


def _segment_doc_for_index(
    *,
    doc_id: str,
    layer: DocLayer,
    body: str,
) -> list[tuple[QueryUnit, str]]:
    """Segment a markdown document into `(QueryUnit, raw_section)` pairs using default settings."""
    turns = _split_chat_turns(body) if layer == "archive" else []
    raw_sections: list[tuple[str | None, str, str]] = (
        list(turns)
        if turns
        else [(None, heading, raw_sec) for heading, raw_sec in _split_h2_sections(body)]
    )

    units: list[tuple[QueryUnit, str]] = []
    for speaker, heading, raw_section in raw_sections:
        if not raw_section:
            continue
        unit_idx = len(units)
        unit = _build_query_unit(
            unit_id=f"{doc_id}#{unit_idx}",
            doc_id=doc_id,
            layer=layer,
            unit_index=unit_idx,
            speaker=speaker,
            heading=heading,
            raw_body=raw_section,
            strip_tool_blocks=True,
            strip_code_blocks=False,
        )
        units.append((unit, raw_section))
    return units


# Values have the same shape on disk and in the directory snapshot.
_FileSnapshot = dict[str, tuple[int, int, str]]


_PREFETCH_WORKERS = 8
_PREFETCH_THRESHOLD = 32
_PREFETCH_CHUNK_SIZE = 64


def _read_utf8_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _collect_vault_files(paths: VaultPaths) -> _FileSnapshot:
    """Read metadata from directory entries. Materialize Paths only for changed files."""
    discovered: _FileSnapshot = {}

    def scan(directory: str, prefix: str, layer: str, *, root: bool = False) -> None:
        try:
            entries = os.scandir(directory)
        except (FileNotFoundError, NotADirectoryError):
            return
        with entries:
            for entry in entries:
                name = entry.name
                if layer != "exports" and entry.is_dir(follow_symlinks=False):
                    scan(entry.path, f"{prefix}/{name}", layer)
                    continue
                # The top-level archive requires the exact .md suffix even on Windows.
                if root and layer == "archive":
                    if name == ".md" or not name.endswith(".md"):
                        continue
                elif not (name.lower() if os.name == "nt" else name).endswith(".md"):
                    continue
                if entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    discovered[f"{prefix}/{name}"] = (st.st_mtime_ns, st.st_size, layer)
                elif entry.is_symlink() and entry.is_file():
                    st = entry.stat(follow_symlinks=True)
                    discovered[f"{prefix}/{name}"] = (st.st_mtime_ns, st.st_size, layer)

    scan(str(paths.archive_dir), paths.archive_dir.name, "archive", root=True)
    scan(str(paths.context_dir), paths.context_dir.name, "context")
    scan(str(paths.exports_dir), paths.exports_dir.name, "exports")
    claims = paths.claims_path
    if claims.is_file():
        st = claims.stat()
        discovered[f"{claims.parent.name}/{claims.name}"] = (st.st_mtime_ns, st.st_size, "claims")
    return discovered


def _indexed_files(conn: sqlite3.Connection) -> _FileSnapshot:
    return {
        path: (mtime, size, layer)
        for path, mtime, size, layer in conn.execute(
            "SELECT relpath, mtime_ns, size_bytes, layer FROM indexed_files"
        )
    }


def _file_order(relpath: str) -> tuple[str, str, str]:
    # Preserve insertion order (and tie-breaking row IDs) independently of scandir order.
    layer, _, name = relpath.partition("/")
    if layer.startswith("."):
        return ("claims", "", name)
    subdir = name.partition("/")[0] if layer == "10_archive" and "/" in name else ""
    return (layer, subdir, name)


_AtomQuery = tuple[str, int, str | None, tuple[str, ...]]
_SafePullQuery = tuple[str, str, int, tuple[str, ...], bool, float, float]


def _database_version(conn: sqlite3.Connection) -> tuple[int, int]:
    # data_version tracks other connections, total_changes tracks our own.
    return conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes


class SearchIndex:
    """Persistent incremental SQLite FTS5 search index stored at `<meta_dir>/search.sqlite`."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir.resolve()
        self.paths = resolve_existing_vault_paths(self.vault_dir)
        self.db_path = self.paths.meta_dir / "search.sqlite"
        self._conn: sqlite3.Connection | None = None
        self._conn_readonly: bool = False
        self._snapshot: _FileSnapshot | None = None
        self._snapshot_version: tuple[int, int] | None = None
        self._meta_cache_version: tuple[int, int] | None = None
        self._meta_schema_version: str | None = None
        self._meta_policy_hash: str | None = None
        self._meta_counts: tuple[int, int, int] | None = None
        self._atom_queries: dict[_AtomQuery, list[IndexedAtomRow]] = {}
        self._safepull_queries: dict[
            _SafePullQuery, tuple[list[IndexedAtomRow], dict[str, int]]
        ] = {}
        self._query_version: tuple[int, int] | None = None

    def _get_conn(self, *, readonly: bool = False) -> sqlite3.Connection:
        if self._conn is not None and self._conn_readonly and not readonly:
            self.close()
        if self._conn is None:
            self._conn = _connect_index_db(self.db_path, readonly=readonly)
            self._conn_readonly = readonly
            if not readonly:
                stored_version = _read_stored_schema_version(self._conn)
                if stored_version != _SCHEMA_VERSION:
                    kept_salt: str | None = None
                    if stored_version is not None:
                        # Keep the vault salt so opaque handles survive a derived-data rebuild.
                        kept_salt = _read_meta_value(self._conn, "vault_salt")
                        self._conn.executescript(_DROP_INDEX_SQL)
                    with self._conn:
                        self._conn.executescript(_SCHEMA_SQL)
                        self._conn.execute(
                            "INSERT OR REPLACE INTO index_meta(key, value) "
                            "VALUES ('schema_version', ?)",
                            (_SCHEMA_VERSION,),
                        )
                        self._conn.execute(
                            "INSERT OR IGNORE INTO index_meta(key, value) "
                            "VALUES ('vault_salt', ?)",
                            (kept_salt or secrets.token_hex(16),),
                        )
        return self._conn

    def reset(self) -> None:
        """Drop and recreate all derived index tables in-place (safe with open WAL readers)."""
        conn = self._get_conn(readonly=False)
        kept_salt = _read_meta_value(conn, "vault_salt")
        conn.executescript(_DROP_INDEX_SQL)
        with conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT OR REPLACE INTO index_meta(key, value) VALUES ('schema_version', ?)",
                (_SCHEMA_VERSION,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO index_meta(key, value) VALUES ('vault_salt', ?)",
                (kept_salt or secrets.token_hex(16),),
            )
        self._snapshot = None
        self._snapshot_version = None
        self._meta_cache_version = None
        self._meta_schema_version = None
        self._meta_policy_hash = None
        self._meta_counts = None
        self._atom_queries.clear()
        self._safepull_queries.clear()

    def close(self) -> None:
        if self._conn is not None:
            with suppress(sqlite3.ProgrammingError):
                self._conn.close()
            self._conn = None
            self._snapshot = None
            self._snapshot_version = None
            self._meta_cache_version = None
            self._meta_schema_version = None
            self._meta_policy_hash = None
            self._meta_counts = None
            self._atom_queries.clear()
            self._safepull_queries.clear()

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _collect_files(self) -> tuple[_FileSnapshot, dict[str, Path]]:
        """Snapshot vault files plus live sources, with the absolute path of each live file."""
        discovered = _collect_vault_files(self.paths)
        live_paths: dict[str, Path] = {}
        sources = load_live_sources(self.paths.config_path)
        if sources:
            live_files = collect_live_files(sources, self.paths.root)
            for relpath, (path, mtime_ns, size_bytes) in live_files.items():
                discovered[relpath] = (mtime_ns, size_bytes, "archive")
                live_paths[relpath] = path
        return discovered, live_paths

    def sync(
        self, vault_dir: Path | None = None, *, policy_hash: str | None = None
    ) -> IndexSyncStats:
        """Incrementally sync vault layers, `claims.jsonl`, and configured live sources.

        Live sources are read in place and stored in the archive layer as `live:<ns>:<relpath>`.
        """
        t0 = time.perf_counter()
        if vault_dir is not None:
            resolved = vault_dir.resolve()
            if resolved != self.vault_dir:
                self.close()
                self.vault_dir = resolved
                self.paths = resolve_existing_vault_paths(self.vault_dir)
                self.db_path = self.paths.meta_dir / "search.sqlite"

        discovered, live_paths = self._collect_files()
        # Hash before loading so a concurrent edit is caught by the next sync, never missed.
        if policy_hash is None:
            policy_hash = _policy_fingerprint(self.paths.meta_dir / _SAFE_PULL_POLICY_FILENAME)
        if self.db_path.is_file():
            conn = self._get_conn(readonly=True)
            version = _database_version(conn)
            if self._meta_cache_version != version:
                self._meta_schema_version = _read_stored_schema_version(conn)
                # An index missing a side table must take the write path once to backfill it.
                self._meta_policy_hash = (
                    _read_meta_value(conn, "safe_pull_policy_hash")
                    if self._meta_schema_version == _SCHEMA_VERSION
                    and _has_doc_status(conn)
                    and _has_routing_nodes(conn)
                    else None
                )
                self._meta_counts = None
                self._meta_cache_version = version
            if self._meta_schema_version != _SCHEMA_VERSION:
                self.close()
            elif self._meta_policy_hash == policy_hash:
                if self._snapshot_version != version:
                    self._snapshot = _indexed_files(conn)
                    self._snapshot_version = version
                if discovered == self._snapshot:
                    if self._meta_counts is None:
                        files_row = conn.execute(
                            "SELECT COUNT(*) AS c FROM indexed_files"
                        ).fetchone()
                        units_row = conn.execute(
                            "SELECT COUNT(*) AS c FROM indexed_units"
                        ).fetchone()
                        claims_row = conn.execute(
                            "SELECT COUNT(*) AS c FROM indexed_claims"
                        ).fetchone()
                        self._meta_counts = (
                            int(files_row["c"]) if files_row is not None else 0,
                            int(units_row["c"]) if units_row is not None else 0,
                            int(claims_row["c"]) if claims_row is not None else 0,
                        )
                    files_indexed, units_indexed, claims_indexed = self._meta_counts
                    return IndexSyncStats(
                        files_added=0,
                        files_updated=0,
                        files_removed=0,
                        files_unchanged=len(discovered),
                        units_indexed=units_indexed,
                        claims_indexed=claims_indexed,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        files_indexed=files_indexed,
                    )
        elif self._conn is not None:
            self.close()

        conn = self._get_conn(readonly=False)
        policy = load_safe_pull_policy(self.vault_dir)
        vault_salt = _read_meta_value(conn, "vault_salt")
        if not vault_salt:
            vault_salt = secrets.token_hex(16)
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta(key, value) VALUES ('vault_salt', ?)",
                    (vault_salt,),
                )

        files_added = 0
        files_updated = 0
        files_removed = 0
        files_unchanged = 0
        malformed_claims_skipped: int | None = None

        prev_iso = conn.isolation_level
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-scan filesystem under the writer lock so concurrent syncs never drop new files.
            discovered, live_paths = self._collect_files()
            policy_hash = _policy_fingerprint(self.paths.meta_dir / _SAFE_PULL_POLICY_FILENAME)
            # Recheck under the writer lock in case another process synced first.
            existing = _indexed_files(conn)
            if not _has_doc_status(conn):
                self._backfill_doc_status(conn, existing, live_paths)
            if not _has_routing_nodes(conn):
                self._backfill_routing_nodes(conn, existing, live_paths)
            # A changed safe-pull.toml re-classifies every atom-bearing file immediately.
            force_atoms = _read_meta_value(conn, "safe_pull_policy_hash") != policy_hash
            removed_paths = sorted(set(existing.keys()) - set(discovered.keys()))

            for relpath in removed_paths:
                layer = existing[relpath][2]
                if layer == "claims":
                    conn.execute("DELETE FROM indexed_claims")
                    malformed_claims_skipped = 0
                conn.execute("DELETE FROM indexed_units WHERE relpath = ?", (relpath,))
                conn.execute("DELETE FROM indexed_files WHERE relpath = ?", (relpath,))
                conn.execute("DELETE FROM doc_status WHERE relpath = ?", (relpath,))
                conn.execute("DELETE FROM routing_nodes WHERE relpath = ?", (relpath,))
                files_removed += 1

            ordered_paths = sorted(discovered, key=_file_order)
            changed_paths: list[str] = []
            for relpath in ordered_paths:
                prev = existing.get(relpath)
                layer = discovered[relpath][2]
                if prev == discovered[relpath] and (not force_atoms or layer == "exports"):
                    files_unchanged += 1
                    continue
                changed_paths.append(relpath)

            bulk_fts = not existing and len(changed_paths) >= _PREFETCH_THRESHOLD
            if bulk_fts:
                conn.execute("DROP TRIGGER IF EXISTS indexed_units_ai")
                conn.execute("DROP TRIGGER IF EXISTS indexed_atoms_ai")

            max_row = conn.execute(
                "SELECT COALESCE(MAX(unit_rowid), 0) AS m FROM indexed_units"
            ).fetchone()
            next_unit_rowid = (int(max_row["m"]) if max_row is not None else 0) + 1

            use_prefetch = (
                sum(1 for rel in changed_paths if discovered[rel][2] != "claims")
                >= _PREFETCH_THRESHOLD
            )
            pool: ThreadPoolExecutor | None = (
                ThreadPoolExecutor(max_workers=_PREFETCH_WORKERS) if use_prefetch else None
            )
            try:
                for chunk_start in range(0, len(changed_paths), _PREFETCH_CHUNK_SIZE):
                    chunk = changed_paths[chunk_start : chunk_start + _PREFETCH_CHUNK_SIZE]
                    prefetched_texts: dict[str, str] = {}
                    if pool is not None:
                        md_chunk = [
                            rel
                            for rel in chunk
                            if discovered[rel][2] != "claims" and rel not in live_paths
                        ]
                        if md_chunk:
                            md_paths = [self.paths.root / rel for rel in md_chunk]
                            for rel, text in zip(
                                md_chunk, pool.map(_read_utf8_text, md_paths), strict=True
                            ):
                                prefetched_texts[rel] = text

                    for relpath in chunk:
                        mtime_ns, size_bytes, layer = discovered[relpath]
                        prev = existing.get(relpath)
                        raw_text = prefetched_texts.pop(relpath, None)
                        live_path = live_paths.get(relpath)
                        if live_path is None:
                            file_path = self.paths.root / relpath
                        else:
                            file_path = live_path
                            try:
                                raw_text = _read_utf8_text(live_path)
                            except OSError:
                                # Another app may lock or delete a live file mid-sync: drop it now
                                # and retry on the next sync instead of failing the whole vault.
                                for table in (
                                    "indexed_units",
                                    "indexed_files",
                                    "doc_status",
                                    "routing_nodes",
                                ):
                                    conn.execute(
                                        f"DELETE FROM {table} WHERE relpath = ?", (relpath,)
                                    )
                                files_removed += 1 if prev is not None else 0
                                continue
                        if prev is not None:
                            files_updated += 1
                        else:
                            files_added += 1

                        if layer == "claims":
                            conn.execute("DELETE FROM indexed_claims")
                        if prev is not None:
                            conn.execute("DELETE FROM indexed_units WHERE relpath = ?", (relpath,))

                        if layer == "claims":
                            malformed_claims_skipped, next_unit_rowid = self._index_claims_file(
                                conn,
                                relpath,
                                file_path,
                                mtime_ns,
                                size_bytes,
                                policy=policy,
                                vault_salt=vault_salt,
                                next_unit_rowid=next_unit_rowid,
                            )
                        else:
                            next_unit_rowid = self._index_markdown_file(
                                conn,
                                relpath=relpath,
                                layer=cast(DocLayer, layer),
                                file_path=file_path,
                                mtime_ns=mtime_ns,
                                size_bytes=size_bytes,
                                policy=policy,
                                vault_salt=vault_salt,
                                next_unit_rowid=next_unit_rowid,
                                raw_text=raw_text,
                            )
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)

            if bulk_fts:
                conn.execute("INSERT INTO units_fts(units_fts) VALUES('rebuild')")
                conn.execute("INSERT INTO atoms_fts(atoms_fts) VALUES('rebuild')")
                conn.execute(
                    "CREATE TRIGGER IF NOT EXISTS indexed_atoms_ai AFTER INSERT ON indexed_atoms "
                    "BEGIN INSERT INTO atoms_fts(rowid, text) VALUES (new.id, new.text); END"
                )
                conn.execute(
                    "CREATE TRIGGER IF NOT EXISTS indexed_units_ai AFTER INSERT ON indexed_units "
                    "BEGIN INSERT INTO units_fts(rowid, title, processed_text) "
                    "VALUES (new.unit_rowid, new.title, new.processed_text); END"
                )

            conn.execute(
                "INSERT OR REPLACE INTO index_meta(key, value) "
                "VALUES ('safe_pull_policy_hash', ?)",
                (policy_hash,),
            )
            if malformed_claims_skipped is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta(key, value) "
                    "VALUES ('malformed_claims_skipped', ?)",
                    (str(malformed_claims_skipped),),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = prev_iso

        return self._sync_stats(
            conn, t0, files_added, files_updated, files_removed, files_unchanged
        )

    def _backfill_doc_status(
        self, conn: sqlite3.Connection, existing: _FileSnapshot, live_paths: dict[str, Path]
    ) -> None:
        """Create `doc_status` in an older index without re-indexing (and un-embedding) files."""
        conn.execute(_DOC_STATUS_SQL)
        for relpath, (_, _, layer) in existing.items():
            if layer == "claims":
                continue
            meta = self._read_frontmatter(relpath, live_paths)
            if meta is not None:
                _store_doc_status(conn, relpath, meta.get("status"))

    def _backfill_routing_nodes(
        self, conn: sqlite3.Connection, existing: _FileSnapshot, live_paths: dict[str, Path]
    ) -> None:
        """Create `routing_nodes` in an older index without re-indexing files."""
        conn.execute(_ROUTING_NODES_SQL)
        for row in conn.execute("SELECT relpath, title, updated_at FROM indexed_files").fetchall():
            relpath = str(row["relpath"])
            if relpath not in existing or not _is_routing_path(relpath, existing[relpath][2]):
                continue
            meta = self._read_frontmatter(relpath, live_paths)
            if meta is not None:
                _store_routing_node(
                    conn,
                    relpath,
                    meta,
                    title=str(row["title"]),
                    updated_at=str(row["updated_at"]),
                )

    def _read_frontmatter(
        self, relpath: str, live_paths: dict[str, Path]
    ) -> dict[str, Any] | None:
        """Frontmatter of an indexed Markdown file, or None if it is no longer readable."""
        is_live = relpath.startswith(LIVE_PREFIX)
        path = live_paths.get(relpath) if is_live else self.paths.root / relpath
        if path is None:
            return None
        try:
            return _safe_parse_frontmatter(_read_utf8_text(path))[0]
        except OSError:
            return None

    @staticmethod
    def _sync_stats(
        conn: sqlite3.Connection,
        t0: float,
        files_added: int,
        files_updated: int,
        files_removed: int,
        files_unchanged: int,
    ) -> IndexSyncStats:
        files_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_files").fetchone()
        units_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_units").fetchone()
        claims_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_claims").fetchone()
        files_indexed = int(files_row["c"]) if files_row is not None else 0
        units_indexed = int(units_row["c"]) if units_row is not None else 0
        claims_indexed = int(claims_row["c"]) if claims_row is not None else 0
        duration_ms = (time.perf_counter() - t0) * 1000.0

        return IndexSyncStats(
            files_added=files_added,
            files_updated=files_updated,
            files_removed=files_removed,
            files_unchanged=files_unchanged,
            units_indexed=units_indexed,
            claims_indexed=claims_indexed,
            duration_ms=duration_ms,
            files_indexed=files_indexed,
        )

    def _index_markdown_file(
        self,
        conn: sqlite3.Connection,
        *,
        relpath: str,
        layer: DocLayer,
        file_path: Path,
        mtime_ns: int,
        size_bytes: int,
        policy: SafePullPolicy,
        vault_salt: str,
        next_unit_rowid: int,
        raw_text: str | None = None,
    ) -> int:
        if raw_text is None:
            raw_text = file_path.read_text(encoding="utf-8", errors="replace")
        meta, body = _safe_parse_frontmatter(raw_text)

        if layer == "context":
            body = _CONTEXT_MARKER_LINE_RE.sub("", _crlf_to_lf(body))
            fallback_prefix = "ctx"
            signal_tier: SignalTier = "A"
            ctx_parts = file_path.relative_to(self.paths.context_dir).parts
            source_subdir = ctx_parts[0] if len(ctx_parts) > 1 else ""
            source_type = str(meta.get("kind") or "context")
            logical_id: str | None = None
        elif layer == "exports":
            fallback_prefix = "export"
            signal_tier = "A"
            source_subdir = ""
            source_type = "export"
            logical_id = None
        elif relpath.startswith(LIVE_PREFIX):
            # Frontmatter ids are not unique across external vaults; derive the id from relpath.
            meta = {key: value for key, value in meta.items() if key != "id"}
            fallback_prefix = "live"
            signal_tier = _coerce_signal_tier(meta.get("signal_tier"), default="B")
            source_subdir = "live"
            source_type = "live"
            logical_id = None
        else:
            fallback_prefix = "doc"
            signal_tier = _coerce_signal_tier(meta.get("signal_tier"), default="B")
            arch_parts = file_path.relative_to(self.paths.archive_dir).parts
            source_subdir = arch_parts[0] if len(arch_parts) > 1 else ""
            source_type = str(meta.get("source_type") or source_subdir or "document")
            raw_lid = meta.get("logical_id")
            logical_id = (
                str(raw_lid).strip() if raw_lid is not None and str(raw_lid).strip() else None
            )

        created_at = _coerce_ts_str(meta.get("created_at"))
        updated_at = _coerce_ts_str(meta.get("updated_at"))
        if not updated_at and relpath.startswith(LIVE_PREFIX):
            modified = datetime.fromtimestamp(mtime_ns / 1e9, tz=UTC)
            updated_at = modified.strftime("%Y-%m-%dT%H:%M:%SZ")
        doc_id, title = _resolve_doc_identity(
            meta,
            body,
            stem=file_path.stem,
            relpath=relpath,
            fallback_prefix=fallback_prefix,
        )

        conn.execute(
            """
            INSERT OR REPLACE INTO indexed_files (
                relpath, layer, mtime_ns, size_bytes, doc_id, logical_id,
                source_type, source_subdir, title, signal_tier, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                relpath,
                layer,
                mtime_ns,
                size_bytes,
                doc_id,
                logical_id,
                source_type,
                source_subdir,
                title,
                signal_tier,
                created_at,
                updated_at,
            ),
        )

        _store_doc_status(conn, relpath, meta.get("status"))
        if _is_routing_path(relpath, layer):
            _store_routing_node(conn, relpath, meta, title=title, updated_at=updated_at)

        segmented = _segment_doc_for_index(doc_id=doc_id, layer=layer, body=body)
        if not segmented:
            return next_unit_rowid

        rows: list[tuple[object, ...]] = []
        rowid_by_idx: dict[int, int] = {}
        for unit, raw_sec in segmented:
            unit_rowid = next_unit_rowid
            next_unit_rowid += 1
            rowid_by_idx[unit.unit_index] = unit_rowid
            dl = len(_TOKEN_RE.findall(unit.text.lower()))
            code_heavy = (
                1
                if unit.raw_char_count > 0 and (unit.code_char_count / unit.raw_char_count) > 0.40
                else 0
            )
            rows.append(
                (
                    unit_rowid,
                    relpath,
                    doc_id,
                    unit.unit_index,
                    layer,
                    title,
                    unit.speaker,
                    _extract_turn_ts(unit.heading),
                    unit.heading,
                    raw_sec,
                    unit.text,
                    dl,
                    unit.raw_char_count,
                    unit.code_char_count,
                    1 if unit.has_table else 0,
                    1 if unit.list_item_count >= 3 else 0,
                    unit.list_item_count,
                    1 if unit.has_subheading else 0,
                    code_heavy,
                    signal_tier,
                    source_type,
                    created_at,
                    updated_at,
                )
            )

        conn.executemany(
            """
            INSERT INTO indexed_units (
                unit_rowid, relpath, doc_id, unit_idx, layer, title, role, turn_ts, heading,
                text, processed_text, dl, raw_char_count, code_char_count,
                has_table, has_list, list_item_count, has_heading, code_heavy,
                tier, source_type, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

        if layer == "exports":
            return next_unit_rowid
        self._index_document_atoms(
            conn,
            relpath=relpath,
            layer=layer,
            doc_id=doc_id,
            logical_id=logical_id,
            title=title,
            body=body,
            tier=signal_tier,
            source_subdir=source_subdir,
            updated_at=updated_at,
            segmented=segmented,
            rowid_by_idx=rowid_by_idx,
            policy=policy,
            vault_salt=vault_salt,
        )
        return next_unit_rowid

    def _index_document_atoms(
        self,
        conn: sqlite3.Connection,
        *,
        relpath: str,
        layer: DocLayer,
        doc_id: str,
        logical_id: str | None,
        title: str,
        body: str,
        tier: str,
        source_subdir: str,
        updated_at: str,
        segmented: Sequence[tuple[QueryUnit, str]],
        rowid_by_idx: dict[int, int],
        policy: SafePullPolicy,
        vault_salt: str,
    ) -> None:

        placed: list[tuple[int, int, RawAtom]] = []  # (unit_rowid, unit_idx, atom)
        group_offset = 0
        for unit, raw_sec in segmented:
            unit_rowid = rowid_by_idx.get(unit.unit_index)
            if unit_rowid is None:
                continue
            atoms = [a for a in _atomize_section(raw_sec, unit.heading) if a.text.strip()]
            if not atoms:
                continue
            # Paragraph groups restart per unit; offset them so psych escalation stays local.
            for atom in atoms:
                shifted = replace(atom, paragraph_group=atom.paragraph_group + group_offset)
                placed.append((unit_rowid, unit.unit_index, shifted))
            group_offset += max(a.paragraph_group for a in atoms) + 1

        if not placed:
            return
        # Policy globs match whole path segments, so expose `live/<ns>/<relpath>` to them;
        # otherwise `**/Health/**` would miss a top-level `live:<ns>:Health/` folder.
        policy_relpath = (
            relpath.replace(":", "/", 2) if relpath.startswith(LIVE_PREFIX) else relpath
        )
        classifications = classify_document_atoms(
            [atom for _, _, atom in placed],
            doc_text=body,
            doc_title=title,
            relpath=policy_relpath,
            layer=layer,
            policy=policy,
        )
        month = _month_str(updated_at)
        rows: list[tuple[object, ...]] = []
        positions: list[tuple[int, int]] = []
        for (unit_rowid, unit_idx, atom), cls in zip(placed, classifications, strict=True):
            if atom.has_code and cls.domain_compartment != "work":
                continue
            positions.append((unit_idx, atom.atom_idx))
            rows.append(
                (
                    compute_atom_handle(vault_salt, doc_id, unit_idx, atom.atom_idx),
                    unit_rowid,
                    relpath,
                    doc_id,
                    logical_id,
                    layer,
                    tier,
                    source_subdir,
                    month,
                    atom.atom_idx,
                    atom.text,
                    cls.domain_compartment,
                    cls.epistemic_role,
                    cls.psych_shield,
                    cls.qid_risk,
                    json.dumps(cls.qid_tags) if cls.qid_tags else "[]",
                    updated_at,
                )
            )

        # executemany leaves the successful prefix inserted. Resume at the failing row.
        inserted = 0

        def batch() -> Iterator[tuple[object, ...]]:
            nonlocal inserted
            for row in rows:
                yield row
                inserted += 1

        try:
            conn.executemany(_ATOM_INSERT_SQL, batch())
        except sqlite3.IntegrityError:
            for i in range(inserted, len(rows)):
                unit_idx, atom_idx = positions[i]
                _insert_atom(
                    conn,
                    vault_salt=vault_salt,
                    doc_key=doc_id,
                    unit_idx=unit_idx,
                    atom_idx=atom_idx,
                    relpath=relpath,
                    values=rows[i][1:],
                )

    def _index_claims_file(
        self,
        conn: sqlite3.Connection,
        relpath: str,
        file_path: Path,
        mtime_ns: int,
        size_bytes: int,
        *,
        policy: SafePullPolicy | None = None,
        vault_salt: str | None = None,
        next_unit_rowid: int = 1,
    ) -> tuple[int, int]:
        conn.execute(
            """
            INSERT OR REPLACE INTO indexed_files (
                relpath, layer, mtime_ns, size_bytes, doc_id, logical_id,
                source_type, source_subdir, title, signal_tier, created_at, updated_at
            ) VALUES (?, 'claims', ?, ?, 'claims_jsonl', NULL, 'claim', '', 'Claims', 'A', '', '')
            """,
            (relpath, mtime_ns, size_bytes),
        )

        malformed_skipped = 0
        # Latest valid line per claim id wins; dict keeps first-seen order for stable rowids.
        latest_claims: dict[str, Claim] = {}
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                parsed = _fast_parse_claim(line)
                if parsed is None:
                    malformed_skipped += 1
                    continue
                latest_claims[parsed.id] = parsed

        doc_unit_idx: dict[str, int] = {}
        unit_rows: list[tuple[object, ...]] = []
        claim_rows: list[tuple[object, ...]] = []
        atom_rows: list[tuple[object, ...]] = []
        atom_positions: list[tuple[str, int, int]] = []

        for claim in latest_claims.values():
            unit_idx = doc_unit_idx.get(claim.doc_id, 0)
            doc_unit_idx[claim.doc_id] = unit_idx + 1

            timestamp = (claim.valid_from or "").strip() or claim.extracted_at.strip()
            parts = [f"[{claim.kind}] {claim.subject}: {claim.statement}"]
            if claim.entities:
                parts.append(f"Entities: {', '.join(claim.entities)}")
            if claim.evidence_quote:
                parts.append(f"Evidence: {claim.evidence_quote}")
            raw_body = "\n".join(parts)

            unit = _build_query_unit(
                unit_id=f"claim:{claim.id}",
                doc_id=claim.doc_id,
                layer="claims",
                unit_index=unit_idx,
                speaker=None,
                heading=f"{claim.subject} ({claim.kind})",
                raw_body=raw_body,
                strip_tool_blocks=True,
                strip_code_blocks=False,
            )
            dl = len(_TOKEN_RE.findall(unit.text.lower()))
            code_heavy = (
                1
                if unit.raw_char_count > 0
                and (unit.code_char_count / unit.raw_char_count) > 0.40
                else 0
            )
            unit_rowid = next_unit_rowid
            next_unit_rowid += 1

            unit_rows.append(
                (
                    unit_rowid,
                    relpath,
                    claim.doc_id,
                    unit_idx,
                    f"{claim.subject} ({claim.kind})",
                    unit.heading,
                    raw_body,
                    unit.text,
                    dl,
                    unit.raw_char_count,
                    unit.code_char_count,
                    1 if unit.has_table else 0,
                    1 if unit.list_item_count >= 3 else 0,
                    unit.list_item_count,
                    1 if unit.has_subheading else 0,
                    code_heavy,
                    claim.kind,
                    timestamp,
                    timestamp,
                )
            )
            claim_rows.append(
                (
                    claim.id,
                    claim.doc_id,
                    claim.source_archive,
                    claim.subject,
                    claim.kind,
                    claim.statement,
                    claim.evidence_quote,
                    json.dumps(list(claim.entities)),
                    timestamp,
                    float(claim.confidence),
                    unit_rowid,
                )
            )
            if policy is None or not vault_salt:
                continue
            atom = atomize_claim(claim.statement, subject=claim.subject, kind=claim.kind)
            if not atom.text.strip():
                continue
            cls = classify_atom(
                atom.text,
                relpath=claim.source_archive or relpath,
                layer="claims",
                policy=policy,
                claim_kind=claim.kind,
            )
            doc_key = f"claims:{claim.doc_id}"
            atom_positions.append((doc_key, unit_idx, atom.atom_idx))
            atom_rows.append(
                (
                    compute_atom_handle(vault_salt, doc_key, unit_idx, atom.atom_idx),
                    unit_rowid,
                    relpath,
                    claim.doc_id,
                    None,
                    "claims",
                    "A",
                    "",
                    _month_str(timestamp),
                    atom.atom_idx,
                    atom.text,
                    cls.domain_compartment,
                    cls.epistemic_role,
                    cls.psych_shield,
                    cls.qid_risk,
                    json.dumps(cls.qid_tags) if cls.qid_tags else "[]",
                    timestamp,
                )
            )

        if unit_rows:
            conn.executemany(
                """
                INSERT INTO indexed_units (
                    unit_rowid, relpath, doc_id, unit_idx, layer, title, role, turn_ts, heading,
                    text, processed_text, dl, raw_char_count, code_char_count,
                    has_table, has_list, list_item_count, has_heading, code_heavy,
                    tier, source_type, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, 'claims', ?, NULL, '', ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, 'A', ?, ?, ?
                )
                """,
                unit_rows,
            )
        if claim_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO indexed_claims (
                    claim_id, doc_id, source_archive, subject, kind, statement,
                    evidence_quote, entities_json, timestamp, confidence, unit_rowid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                claim_rows,
            )
        if atom_rows and vault_salt:
            inserted = 0

            def _claim_atom_batch() -> Iterator[tuple[object, ...]]:
                nonlocal inserted
                for row in atom_rows:
                    yield row
                    inserted += 1

            try:
                conn.executemany(_ATOM_INSERT_SQL, _claim_atom_batch())
            except sqlite3.IntegrityError:
                for i in range(inserted, len(atom_rows)):
                    doc_key, unit_idx, atom_idx = atom_positions[i]
                    _insert_atom(
                        conn,
                        vault_salt=vault_salt,
                        doc_key=doc_key,
                        unit_idx=unit_idx,
                        atom_idx=atom_idx,
                        relpath=relpath,
                        values=atom_rows[i][1:],
                    )
        return malformed_skipped, next_unit_rowid

    def search_fast(
        self,
        query_text: str,
        *,
        layers: Sequence[str] = ("archive", "context", "claims"),
        tiers: Sequence[str] = ("A", "B"),
        source_types: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 25,
    ) -> list[FastSearchHit]:
        """Sub-20ms FTS5 BM25 search over indexed units with safe query escaping."""
        if limit <= 0 or not layers or not tiers:
            return []
        if not self.db_path.is_file():
            return []
        if _is_stopword_only_query(query_text):
            return []

        fts_expr = _build_fts5_query(query_text, operator="AND", strip_stopwords=True)
        if fts_expr is None:
            return []

        conn = self._get_conn(readonly=True)
        raw_limit = limit * _FTS_RAW_LIMIT_FACTOR
        hits = self._run_fts_query(
            conn,
            fts_expr=fts_expr,
            layers=layers,
            tiers=tiers,
            source_types=source_types,
            since=since,
            until=until,
            limit=raw_limit,
        )
        if not hits:
            or_expr = _build_fts5_query(query_text, operator="OR", strip_stopwords=True)
            if or_expr is not None and or_expr != fts_expr:
                hits = self._run_fts_query(
                    conn,
                    fts_expr=or_expr,
                    layers=layers,
                    tiers=tiers,
                    source_types=source_types,
                    since=since,
                    until=until,
                    limit=raw_limit,
                )
        return _dedupe_hits(_apply_status_multipliers(conn, hits))[:limit]

    def _run_fts_query(
        self,
        conn: sqlite3.Connection,
        *,
        fts_expr: str,
        layers: Sequence[str],
        tiers: Sequence[str],
        source_types: Sequence[str] | None,
        since: str | None,
        until: str | None,
        limit: int,
    ) -> list[FastSearchHit]:
        filters, filter_params = _unit_filters(
            layers=layers, tiers=tiers, source_types=source_types, since=since, until=until
        )
        where_clauses = ["units_fts MATCH ?", *filters]
        params: list[object] = [fts_expr, *filter_params, limit]
        sql = f"""
            SELECT
                u.unit_rowid,
                u.doc_id,
                u.relpath,
                u.title,
                u.layer,
                u.source_type,
                u.tier,
                u.updated_at,
                u.role,
                f.logical_id,
                -bm25(units_fts, 3.0, 1.0) AS score,
                snippet(units_fts, 1, '[', ']', '...', 24) AS snippet,
                substr(u.processed_text, 1, {_TITLE_ONLY_EXCERPT_SOURCE_CHARS:d}) AS lead_text
            FROM units_fts
            JOIN indexed_units AS u ON u.unit_rowid = units_fts.rowid
            LEFT JOIN indexed_files AS f ON f.relpath = u.relpath
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25(units_fts, 3.0, 1.0) ASC, u.updated_at DESC, u.doc_id ASC
            LIMIT ?
        """
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

        hits: list[FastSearchHit] = []
        for r in rows:
            snippet = str(r["snippet"] or "")
            if "[" not in snippet:
                # Title-only hit: FTS5 has nothing to highlight in the body column.
                snippet = _make_semantic_snippet(
                    str(r["lead_text"] or ""), max_chars=_TITLE_ONLY_EXCERPT_CHARS
                )
            hits.append(
                FastSearchHit(
                    unit_rowid=int(r["unit_rowid"]),
                    doc_id=str(r["doc_id"]),
                    relpath=str(r["relpath"]),
                    title=str(r["title"]),
                    layer=str(r["layer"]),
                    source_type=str(r["source_type"]),
                    tier=str(r["tier"]),
                    updated_at=str(r["updated_at"]),
                    role=str(r["role"]) if r["role"] is not None else None,
                    score=float(r["score"]),
                    snippet=snippet,
                    logical_id=str(r["logical_id"]) if r["logical_id"] is not None else None,
                )
            )
        return hits

    @staticmethod
    def _lexical_candidate_ids(
        conn: sqlite3.Connection,
        query_text: str,
        *,
        filters: Sequence[str],
        filter_params: Sequence[object],
        limit: int,
    ) -> list[int]:
        """Top unit rowids by BM25 (`AND -> OR`), without building snippets or hits."""
        operators: tuple[Literal["AND", "OR"], ...] = ("AND", "OR")
        for operator in operators:
            expr = _build_fts5_query(query_text, operator=operator, strip_stopwords=True)
            if expr is None:
                return []
            try:
                rows = conn.execute(
                    f"""
                    SELECT u.unit_rowid
                    FROM units_fts
                    JOIN indexed_units AS u ON u.unit_rowid = units_fts.rowid
                    WHERE {' AND '.join(['units_fts MATCH ?', *filters])}
                    ORDER BY bm25(units_fts, 3.0, 1.0) ASC, u.updated_at DESC, u.doc_id ASC
                    LIMIT ?
                    """,
                    [expr, *filter_params, limit],
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            if rows:
                return [int(r["unit_rowid"]) for r in rows]
        return []

    def _atom_conn(self) -> sqlite3.Connection | None:
        if not self.db_path.is_file():
            return None
        conn = self._get_conn(readonly=True)
        if _read_stored_schema_version(conn) != _SCHEMA_VERSION:
            return None
        return conn

    def search_atoms(
        self,
        query_text: str,
        *,
        limit: int = 40,
        compartment: str | None = None,
        epistemic: Sequence[str] | None = None,
    ) -> list[IndexedAtomRow]:
        """Stopword-aware FTS5 `AND -> OR` atom search.

        Returns candidates across all compartments unless `compartment` is given; callers must
        gate every row before emitting text or handles.
        """
        limit = min(limit, _ATOM_SEARCH_MAX_LIMIT)
        if limit <= 0 or _is_stopword_only_query(query_text):
            return []
        and_expr = _build_fts5_query(query_text, operator="AND", strip_stopwords=True)
        if and_expr is None:
            return []
        conn = self._atom_conn()
        if conn is None:
            return []
        rows = self._run_atom_query(
            conn, and_expr, limit=limit, compartment=compartment, epistemic=epistemic
        )
        if not rows:
            or_expr = _build_fts5_query(query_text, operator="OR", strip_stopwords=True)
            if or_expr is not None and or_expr != and_expr:
                rows = self._run_atom_query(
                    conn, or_expr, limit=limit, compartment=compartment, epistemic=epistemic
                )
        return rows

    def search_atoms_for_safepull(
        self,
        query_text: str,
        *,
        target: str,
        limit: int = 40,
        epistemic: Sequence[str] | None = None,
        l2_enabled: bool = False,
        psych_thresh: float = 0.58,
        bio_thresh: float = 0.62,
    ) -> tuple[list[IndexedAtomRow], dict[str, int]]:
        """`(target candidates, withheld counts by reason)` from one FTS5 pass per operator.

        Counts cover non-target atoms among the top unfiltered matches. Only target rows are
        loaded, and callers must still gate each of them before emitting text or handles.
        """
        limit = min(limit, _ATOM_SEARCH_MAX_LIMIT)
        if limit <= 0 or _is_stopword_only_query(query_text):
            return [], {}
        and_expr = _build_fts5_query(query_text, operator="AND", strip_stopwords=True)
        if and_expr is None:
            return [], {}
        conn = self._atom_conn()
        if conn is None:
            return [], {}

        self._refresh_query_caches(conn)
        roles = tuple(epistemic or ())
        key = (and_expr, target, limit, roles, l2_enabled, psych_thresh, bio_thresh)
        cached = self._safepull_queries.get(key)
        if cached is not None and not conn.in_transaction:
            return cached[0].copy(), cached[1].copy()

        has_status = _has_doc_status(conn)
        params: dict[str, object] = {
            "target": target,
            "any_role": not roles,
            "roles": json.dumps(roles),
            "tally_limit": _WITHHELD_TALLY_LIMIT,
            "target_limit": limit,
            "l2": l2_enabled,
            "psych": psych_thresh,
            "bio": bio_thresh,
        }
        safepull_sql = _SAFEPULL_SQL_WITH_STATUS if has_status else _SAFEPULL_SQL_NO_STATUS
        or_expr = _build_fts5_query(query_text, operator="OR", strip_stopwords=True)
        exprs = [and_expr] if or_expr is None or or_expr == and_expr else [and_expr, or_expr]
        withheld: dict[str, int] = {}
        scores: dict[int, float] = {}
        tallied = False
        for expr in exprs:
            try:
                found = conn.execute(safepull_sql, {**params, "expr": expr}).fetchall()
            except sqlite3.OperationalError:
                return [], {}
            total = sum(int(r["val"]) for r in found if r["kind"] == "total")
            if total and not tallied:
                # The tally describes the first operator with any match, even if the target
                # compartment itself needs the broader one.
                withheld = {
                    str(r["label"]): int(r["val"]) for r in found if r["kind"] == "withheld"
                }
                tallied = True
            scores = {int(r["label"]): float(r["val"]) for r in found if r["kind"] == "target"}
            if scores:
                break

        rows: list[IndexedAtomRow] = []
        if scores:
            loaded = conn.execute(
                f"""
                {_ATOM_SELECT}
                FROM indexed_atoms AS a
                LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
                WHERE a.id IN (SELECT value FROM json_each(?))
                """,
                (json.dumps(list(scores)),),
            ).fetchall()
            rows = [_atom_from_row(r, score=scores[int(r["id"])]) for r in loaded]
            rows.sort(key=lambda a: a.id)
            rows.sort(key=lambda a: a.updated_at, reverse=True)
            rows.sort(key=lambda a: a.score, reverse=True)
            rows = rows[:limit]
        if not conn.in_transaction:
            if len(self._safepull_queries) >= 4:
                self._safepull_queries.clear()
            self._safepull_queries[key] = (rows.copy(), withheld.copy())
        return rows, withheld

    def _refresh_query_caches(self, conn: sqlite3.Connection) -> None:
        """Drop cached lexical hits as soon as any connection has changed the database."""
        version = _database_version(conn)
        if self._query_version != version:
            self._atom_queries.clear()
            self._safepull_queries.clear()
            self._query_version = version

    def _run_atom_query(
        self,
        conn: sqlite3.Connection,
        fts_expr: str,
        *,
        limit: int,
        compartment: str | None,
        epistemic: Sequence[str] | None,
    ) -> list[IndexedAtomRow]:
        # Only cache immutable lexical hits. Every pull still evaluates the current
        # policy, redactions, session budget and audit for each candidate.
        self._refresh_query_caches(conn)
        key = (fts_expr, limit, compartment, tuple(epistemic or ()))
        if not conn.in_transaction and key in self._atom_queries:
            return self._atom_queries[key].copy()

        where = ["atoms_fts MATCH ?"]
        params: list[object] = [fts_expr]
        if compartment is not None:
            where.append("a.domain_compartment = ?")
            params.append(compartment)
        if epistemic:
            where.append(f"a.epistemic_role IN ({','.join('?' for _ in epistemic)})")
            params.extend(epistemic)
        params.append(limit)
        has_status = _has_doc_status(conn)
        status_join = "LEFT JOIN doc_status AS ds ON ds.relpath = a.relpath" if has_status else ""
        bm_expr = f"bm25(atoms_fts) * ({_STATUS_MULT_SQL})" if has_status else "bm25(atoms_fts)"
        sql = f"""
            {_ATOM_SELECT}, -({bm_expr}) AS score
            FROM atoms_fts
            JOIN indexed_atoms AS a ON a.id = atoms_fts.rowid
            LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
            {status_join}
            WHERE {' AND '.join(where)}
            ORDER BY {bm_expr} ASC, a.updated_at DESC, a.id ASC
            LIMIT ?
        """
        try:
            found = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        rows = [_atom_from_row(r, score=float(r["score"])) for r in found]
        if not conn.in_transaction:
            # At most one full pair of unfiltered/filtered AND and OR lookups.
            if len(self._atom_queries) >= 4:
                self._atom_queries.clear()
            self._atom_queries[key] = rows.copy()
        return rows

    def fetch_atoms_by_handles(self, handles: Sequence[str]) -> dict[str, IndexedAtomRow]:
        wanted = list(dict.fromkeys(h for h in handles if h))
        conn = self._atom_conn() if wanted else None
        if conn is None:
            return {}
        rows = conn.execute(
            f"""
            {_ATOM_SELECT}
            FROM indexed_atoms AS a
            LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
            WHERE a.handle IN ({','.join('?' for _ in wanted)})
            """,
            wanted,
        ).fetchall()
        return {str(r["handle"]): _atom_from_row(r) for r in rows}

    def get_sibling_atoms(self, unit_rowid: int, *, exclude_handle: str) -> list[IndexedAtomRow]:
        conn = self._atom_conn()
        if conn is None:
            return []
        rows = conn.execute(
            f"""
            {_ATOM_SELECT}
            FROM indexed_atoms AS a
            LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
            WHERE a.unit_rowid = ? AND a.handle != ?
            ORDER BY a.atom_idx ASC, a.id ASC
            """,
            (unit_rowid, exclude_handle),
        ).fetchall()
        return [_atom_from_row(r) for r in rows]

    def get_compartment_counts(self) -> dict[str, int]:
        conn = self._atom_conn()
        if conn is None:
            return {}
        return {
            str(r["k"]): int(r["c"])
            for r in conn.execute(
                "SELECT domain_compartment AS k, COUNT(*) AS c FROM indexed_atoms "
                "GROUP BY domain_compartment ORDER BY domain_compartment"
            )
        }

    def get_epistemic_counts(self, *, work_only: bool = False) -> dict[str, int]:
        conn = self._atom_conn()
        if conn is None:
            return {}
        where = (
            "WHERE domain_compartment = 'work' AND psych_shield = 'NONE' " if work_only else ""
        )
        return {
            str(r["k"]): int(r["c"])
            for r in conn.execute(
                f"SELECT epistemic_role AS k, COUNT(*) AS c FROM indexed_atoms {where}"
                "GROUP BY epistemic_role ORDER BY epistemic_role"
            )
        }

    def list_work_context_topics(self) -> list[tuple[str, int]]:
        """`(slug, atom_count)` for context notes whose every atom is clean `work`."""
        conn = self._atom_conn()
        if conn is None:
            return []
        rows = conn.execute(
            """
            SELECT relpath, COUNT(*) AS c,
                   SUM(CASE WHEN domain_compartment = 'work' AND psych_shield = 'NONE'
                            THEN 0 ELSE 1 END) AS bad
            FROM indexed_atoms
            WHERE layer = 'context'
            GROUP BY relpath
            ORDER BY relpath
            """
        ).fetchall()
        return [
            (Path(str(r["relpath"])).stem, int(r["c"]))
            for r in rows
            if int(r["bad"]) == 0 and int(r["c"]) > 0
        ]

    def has_indexed_files(self) -> bool:
        conn = self._atom_conn()
        if conn is None:
            return False
        return conn.execute("SELECT 1 FROM indexed_files LIMIT 1").fetchone() is not None

    def is_index_ready(self, *, policy_hash: str) -> bool:
        """Whether queries can be served without `sync()`; does not detect changed files."""
        try:
            conn = self._atom_conn()
            return (
                conn is not None
                and _read_meta_value(conn, "safe_pull_policy_hash") == policy_hash
                and _has_doc_status(conn)
                and _has_routing_nodes(conn)
                and self.has_indexed_files()
            )
        except sqlite3.DatabaseError:
            return False

    def list_clean_routing_nodes(self) -> list[dict[str, object]]:
        """Routing nodes whose every indexed atom is clean `work`, router docs first.

        Only body atoms are classified: callers must gate `title`, `summary` and `slices`
        before emitting them.
        """
        conn = self._atom_conn()
        if conn is None or not _has_routing_nodes(conn):
            return []
        rows = conn.execute(
            """
            SELECT r.relpath, r.slug, r.title, r.summary, r.slices_json, r.status, r.priority,
                   r.updated_at, r.is_router_doc
            FROM routing_nodes AS r
            JOIN indexed_units AS u ON u.relpath = r.relpath
            JOIN indexed_atoms AS a ON a.unit_rowid = u.unit_rowid
            GROUP BY r.relpath
            HAVING SUM(a.domain_compartment != 'work' OR a.psych_shield != 'NONE') = 0
            ORDER BY r.is_router_doc DESC, r.priority ASC, r.updated_at DESC, r.relpath ASC
            """
        ).fetchall()
        return [
            {
                "relpath": str(r["relpath"]),
                "slug": str(r["slug"]),
                "title": str(r["title"]),
                "summary": str(r["summary"]),
                "slices": [str(s) for s in json.loads(str(r["slices_json"]))],
                "status": str(r["status"]),
                "priority": int(r["priority"]),
                "updated_at": str(r["updated_at"]),
                "is_router_doc": bool(r["is_router_doc"]),
            }
            for r in rows
        ]

    def list_live_namespaces(self) -> list[tuple[str, int]]:
        """Sorted `(namespace, file_count)` of indexed live sources, without their paths."""
        conn = self._atom_conn()
        if conn is None:
            return []
        counts = Counter(
            str(r["relpath"]).split(":", 2)[1]
            for r in conn.execute(
                "SELECT relpath FROM indexed_files WHERE relpath LIKE ?", (f"{LIVE_PREFIX}%",)
            )
        )
        return sorted(counts.items())

    def _resolve_base_url(self, base_url: str | None) -> str:
        """Explicit `base_url`, else `[llm].base_url` from the vault `config.toml`, else default."""
        if base_url is not None:
            return base_url
        if self.paths.config_path.is_file():
            return load_config(self.paths.config_path).llm.base_url
        return DEFAULT_BASE_URL

    def embed_missing(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        batch_size: int = 32,
        limit: int | None = None,
    ) -> EmbedStats:
        """Incrementally embed indexed units missing from `unit_embeddings` (or stale model)."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")

        t0 = time.perf_counter()
        endpoint = self._resolve_base_url(base_url)

        with LocalEmbeddingClient(base_url=endpoint, model=model) as client:
            model_id = client.resolve_model()
            conn = self._get_conn(readonly=False)

            total_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_units").fetchone()
            units_total = int(total_row["c"]) if total_row is not None else 0

            already_row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(dims), 0) AS d "
                "FROM unit_embeddings WHERE model_id = ?",
                (model_id,),
            ).fetchone()
            units_skipped = int(already_row["c"]) if already_row is not None else 0
            dims = int(already_row["d"]) if already_row is not None else 0

            if limit == 0:
                return EmbedStats(
                    model_id=model_id,
                    units_embedded=0,
                    units_skipped=units_skipped,
                    units_total=units_total,
                    dims=dims,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )

            missing_sql = """
                SELECT u.unit_rowid, u.title, u.processed_text
                FROM indexed_units AS u
                LEFT JOIN unit_embeddings AS e ON e.unit_rowid = u.unit_rowid
                WHERE e.unit_rowid IS NULL OR e.model_id != ?
                ORDER BY u.unit_rowid ASC
            """
            params: list[object] = [model_id]
            if limit is not None:
                missing_sql += " LIMIT ?"
                params.append(limit)

            missing_rows = conn.execute(missing_sql, params).fetchall()
            units_embedded = 0

            for offset in range(0, len(missing_rows), batch_size):
                batch_rows = missing_rows[offset : offset + batch_size]
                batch_texts: list[str] = []
                for row in batch_rows:
                    title = str(row["title"]).strip()
                    body = str(row["processed_text"]).strip()
                    combined = f"{title}\n{body}".strip() if title else body
                    batch_texts.append((combined or " ")[:6000])

                vectors = client.embed_texts(batch_texts, batch_size=batch_size)
                insert_rows: list[tuple[int, str, int, float, bytes]] = []
                for row, vec in zip(batch_rows, vectors, strict=True):
                    blob, norm = pack_vector(vec)
                    vec_dims = len(vec)
                    if vec_dims > 0:
                        dims = vec_dims
                    insert_rows.append(
                        (int(row["unit_rowid"]), model_id, vec_dims, norm, blob)
                    )

                with conn:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO unit_embeddings (
                            unit_rowid, model_id, dims, norm, vec
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        insert_rows,
                    )
                units_embedded += len(insert_rows)

        return EmbedStats(
            model_id=model_id,
            units_embedded=units_embedded,
            units_skipped=units_skipped,
            units_total=units_total,
            dims=dims,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # Layer 2: atom embeddings and subspace prototypes ------------------------------------

    def _ensure_subspace_prototypes(
        self,
        conn: sqlite3.Connection,
        client: LocalEmbeddingClient,
        model_id: str,
        *,
        batch_size: int,
    ) -> bool:
        """Embed and store missing prototype bases for `model_id`. True if any axis was built."""
        cached = {
            str(r["axis"])
            for r in conn.execute(
                "SELECT DISTINCT axis FROM subspace_prototypes WHERE model_id = ?", (model_id,)
            )
        }
        built = False
        for axis, seeds in PROTOTYPE_SEEDS.items():
            if axis in cached:
                continue
            vecs = client.embed_texts(list(seeds), batch_size=batch_size)
            basis = build_orthonormal_basis(vecs, max_components=6)
            rows: list[tuple[str, str, int, int, bytes]] = []
            for vec_idx, q in enumerate(basis):
                blob, _ = pack_vector(q)
                rows.append((axis, model_id, vec_idx, len(q), blob))
            with conn:
                conn.execute(
                    "DELETE FROM subspace_prototypes WHERE axis = ? AND model_id = ?",
                    (axis, model_id),
                )
                conn.executemany(
                    "INSERT INTO subspace_prototypes (axis, model_id, vec_idx, dims, vec) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
            built = built or bool(rows)
        return built

    def embed_atoms_and_subspace(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        batch_size: int = 32,
        limit: int | None = None,
    ) -> EmbedStats:
        """Embed atoms missing for the active model and store psych/bio projection scores."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")

        t0 = time.perf_counter()
        endpoint = self._resolve_base_url(base_url)

        with LocalEmbeddingClient(base_url=endpoint, model=model) as client:
            model_id = client.resolve_model()
            conn = self._get_conn(readonly=False)
            rebuilt = self._ensure_subspace_prototypes(
                conn, client, model_id, batch_size=batch_size
            )
            _, bases = self.load_subspace_bases(model_id)
            psych_basis = bases.get("psych", [])
            bio_basis = bases.get("bio", [])

            total_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_atoms").fetchone()
            atoms_total = int(total_row["c"]) if total_row is not None else 0
            already_row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(dims), 0) AS d "
                "FROM atom_embeddings WHERE model_id = ?",
                (model_id,),
            ).fetchone()
            atoms_skipped = int(already_row["c"]) if already_row is not None else 0
            dims = int(already_row["d"]) if already_row is not None else 0

            if rebuilt:
                # New prototypes invalidate stored scores; rescore from stored vectors.
                rescored: list[tuple[float, float, int]] = []
                for r in conn.execute(
                    "SELECT atom_id, vec FROM atom_embeddings WHERE model_id = ?", (model_id,)
                ).fetchall():
                    stored = unpack_vector(bytes(r["vec"]))
                    rescored.append(
                        (
                            subspace_projection_norm(stored, psych_basis),
                            subspace_projection_norm(stored, bio_basis),
                            int(r["atom_id"]),
                        )
                    )
                with conn:
                    conn.executemany(
                        "UPDATE atom_embeddings SET psych_proj_score = ?, bio_proj_score = ? "
                        "WHERE atom_id = ?",
                        rescored,
                    )

            missing_rows: list[sqlite3.Row] = []
            if limit != 0:
                missing_sql = """
                    SELECT a.id, a.text
                    FROM indexed_atoms AS a
                    LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
                    WHERE e.atom_id IS NULL OR e.model_id != ?
                    ORDER BY a.id ASC
                """
                params: list[object] = [model_id]
                if limit is not None:
                    missing_sql += " LIMIT ?"
                    params.append(limit)
                missing_rows = conn.execute(missing_sql, params).fetchall()

            atoms_embedded = 0
            for offset in range(0, len(missing_rows), batch_size):
                batch_rows = missing_rows[offset : offset + batch_size]
                texts = [(str(r["text"]).strip() or " ")[:6000] for r in batch_rows]
                vectors = client.embed_texts(texts, batch_size=batch_size)
                insert_rows: list[tuple[int, str, int, float, bytes, float, float]] = []
                for row, vec in zip(batch_rows, vectors, strict=True):
                    blob, norm = pack_vector(vec)
                    if vec:
                        dims = len(vec)
                    insert_rows.append(
                        (
                            int(row["id"]),
                            model_id,
                            len(vec),
                            norm,
                            blob,
                            subspace_projection_norm(vec, psych_basis),
                            subspace_projection_norm(vec, bio_basis),
                        )
                    )
                with conn:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO atom_embeddings (
                            atom_id, model_id, dims, norm, vec, psych_proj_score, bio_proj_score
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        insert_rows,
                    )
                atoms_embedded += len(insert_rows)

        return EmbedStats(
            model_id=model_id,
            units_embedded=atoms_embedded,
            units_skipped=atoms_skipped,
            units_total=atoms_total,
            dims=dims,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def load_subspace_bases(
        self, model_id: str | None = None
    ) -> tuple[str | None, dict[str, list[list[float]]]]:
        """`(model_id, {axis: orthonormal basis})`; auto-picks the best-covered model if None."""
        conn = self._atom_conn()
        if conn is None:
            return None, {}
        try:
            if model_id is None:
                row = conn.execute(
                    """
                    SELECT p.model_id,
                           (SELECT COUNT(*) FROM atom_embeddings AS e
                            WHERE e.model_id = p.model_id) AS c
                    FROM (SELECT DISTINCT model_id FROM subspace_prototypes) AS p
                    ORDER BY c DESC, p.model_id ASC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    return None, {}
                model_id = str(row["model_id"])
            rows = conn.execute(
                "SELECT axis, vec FROM subspace_prototypes WHERE model_id = ? "
                "ORDER BY axis ASC, vec_idx ASC",
                (model_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            return None, {}
        bases: dict[str, list[list[float]]] = {}
        for r in rows:
            bases.setdefault(str(r["axis"]), []).append(list(unpack_vector(bytes(r["vec"]))))
        return (model_id if bases else None), bases

    def get_atom_embeddings(
        self, atom_ids: Sequence[int], model_id: str
    ) -> dict[int, tuple[list[float], float, float]]:
        """`{atom_id: (vec, psych_proj_score, bio_proj_score)}` for atoms embedded by model."""
        wanted = list(dict.fromkeys(int(i) for i in atom_ids))
        conn = self._atom_conn() if wanted else None
        if conn is None:
            return {}
        out: dict[int, tuple[list[float], float, float]] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            try:
                rows = conn.execute(
                    f"""
                    SELECT atom_id, vec, psych_proj_score, bio_proj_score
                    FROM atom_embeddings
                    WHERE model_id = ? AND atom_id IN ({','.join('?' for _ in chunk)})
                    """,
                    [model_id, *chunk],
                ).fetchall()
            except sqlite3.OperationalError:
                return {}
            for r in rows:
                out[int(r["atom_id"])] = (
                    list(unpack_vector(bytes(r["vec"]))),
                    float(r["psych_proj_score"]),
                    float(r["bio_proj_score"]),
                )
        return out

    def search_atoms_semantic(
        self,
        query_vec: Sequence[float],
        *,
        model_id: str,
        forbid_basis: Sequence[Sequence[float]],
        compartment: str | None = None,
        epistemic: Sequence[str] | None = None,
        limit: int = 40,
        candidate_ids: Sequence[int] | None = None,
    ) -> list[tuple[IndexedAtomRow, float]]:
        """Top atoms by `cosine_in_nullspace(query_vec, atom_vec, forbid_basis)`.

        `candidate_ids` restricts scoring to those atoms. Callers must gate every row before
        emitting text or handles.
        """
        if candidate_ids is not None and not candidate_ids:
            return []
        limit = min(limit, _ATOM_SEARCH_MAX_LIMIT)
        conn = self._atom_conn()
        if conn is None or limit <= 0 or not query_vec:
            return []
        q_null = project_out_subspace(query_vec, forbid_basis)
        if not any(q_null):
            return []

        where = ["e.model_id = ?", "e.dims = ?"]
        params: list[object] = [model_id, len(query_vec)]
        if compartment is not None:
            where.append("a.domain_compartment = ?")
            params.append(compartment)
        if epistemic:
            where.append(f"a.epistemic_role IN ({','.join('?' for _ in epistemic)})")
            params.extend(epistemic)
        if candidate_ids is not None:
            where.append("a.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps([int(i) for i in candidate_ids]))
        sql = f"""
            SELECT e.atom_id, e.norm, e.vec
            FROM atom_embeddings AS e
            JOIN indexed_atoms AS a ON a.id = e.atom_id
            WHERE {' AND '.join(where)}
        """

        # Equivalent to `cosine_in_nullspace` without materializing a projected copy per atom:
        # q_null lies in the nullspace, so q_null . P(a) == q_null . a and
        # |P(unit a)|^2 == 1 - sum((unit a . b)^2) for an orthonormal forbid basis.
        scored: list[tuple[float, int]] = []
        try:
            cursor = conn.execute(sql, params)
            for r in cursor:
                norm = float(r["norm"])
                if norm <= 1e-12:
                    continue
                vec = vector_view(bytes(r["vec"]))
                residual_sq = 1.0 - sum(
                    (dot_product(vec, q) / norm) ** 2 for q in forbid_basis
                )
                if residual_sq < 1e-6:
                    # Near-degenerate: take the explicit, numerically safer path.
                    score = dot_product(q_null, project_out_subspace(vec, forbid_basis))
                else:
                    score = dot_product(q_null, vec) / norm / math.sqrt(residual_sq)
                scored.append((score, int(r["atom_id"])))
        except sqlite3.OperationalError:
            return []

        top = heapq.nlargest(limit, scored, key=lambda pair: (pair[0], -pair[1]))
        if not top:
            return []
        ids = [atom_id for _, atom_id in top]
        rows = conn.execute(
            f"""
            {_ATOM_SELECT}
            FROM indexed_atoms AS a
            LEFT JOIN atom_embeddings AS e ON e.atom_id = a.id
            WHERE a.id IN ({','.join('?' for _ in ids)})
            """,
            ids,
        ).fetchall()
        by_id = {int(r["id"]): r for r in rows}
        return [
            (_atom_from_row(by_id[atom_id], score=score), score)
            for score, atom_id in top
            if atom_id in by_id
        ]

    def search_hybrid(
        self,
        query_text: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        layers: Sequence[str] = ("archive", "context", "claims"),
        tiers: Sequence[str] = ("A", "B"),
        source_types: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 25,
        rrf_k: int = 60,
        recency_weight: float = 0.15,
    ) -> list[FastSearchHit]:
        """Hybrid FTS5 BM25 + local semantic cosine search fused via Reciprocal Rank Fusion."""
        if base_url is not None:
            validate_loopback_url(base_url)
        if limit <= 0 or not layers or not tiers or not query_text.strip():
            return []
        if not self.db_path.is_file():
            return []
        if _is_stopword_only_query(query_text):
            return []

        candidate_limit = max(limit * 3, limit)
        lex_hits = self.search_fast(
            query_text,
            layers=layers,
            tiers=tiers,
            source_types=source_types,
            since=since,
            until=until,
            limit=candidate_limit,
        )

        conn = self._get_conn(readonly=True)

        def lexical_fallback() -> list[FastSearchHit]:
            hits = _apply_recency_fallback(lex_hits, limit=limit, recency_weight=recency_weight)
            return _apply_status_multipliers(conn, hits)

        try:
            embed_info = conn.execute(
                """
                SELECT model_id, COUNT(*) AS c
                FROM unit_embeddings
                GROUP BY model_id
                ORDER BY c DESC
                LIMIT 1
                """
            ).fetchone()
        except sqlite3.OperationalError:
            return lexical_fallback()

        if embed_info is None or int(embed_info["c"]) <= 0:
            return lexical_fallback()

        stored_model_id = str(embed_info["model_id"])
        endpoint = self._resolve_base_url(base_url)
        try:
            with LocalEmbeddingClient(
                base_url=endpoint,
                model=model or stored_model_id,
                timeout_seconds=10.0,
            ) as client:
                query_vecs = client.embed_texts([query_text], batch_size=1)
                active_model_id = client.resolve_model()
        except (LlmClientError, httpx.HTTPError, OSError):
            return lexical_fallback()

        if not query_vecs or not query_vecs[0]:
            return lexical_fallback()

        query_vec = query_vecs[0]
        query_dims = len(query_vec)
        query_norm = math.sqrt(float(math.sumprod(query_vec, query_vec)))
        if query_norm <= 0.0:
            return lexical_fallback()

        filters, filter_params = _unit_filters(
            layers=layers, tiers=tiers, source_types=source_types, since=since, until=until
        )
        where_clauses = ["e.dims = ?", "e.model_id = ?", *filters]
        params: list[object] = [query_dims, active_model_id, *filter_params]

        embedded_rows = int(embed_info["c"])
        if active_model_id != stored_model_id:
            count_row = conn.execute(
                "SELECT COUNT(*) AS c FROM unit_embeddings WHERE model_id = ?", (active_model_id,)
            ).fetchone()
            embedded_rows = int(count_row["c"])
        base_where = list(where_clauses)
        base_params = list(params)
        was_staged = False
        if embedded_rows > _STAGED_RERANK_MIN_EMBEDDINGS:
            staged_ids = self._lexical_candidate_ids(
                conn,
                query_text,
                filters=filters,
                filter_params=filter_params,
                limit=max(limit * 10, 256),
            )
            # Gate on this set, not `lex_hits`, which is capped at `limit * 3`. Too few lexical
            # matches means the query needs the full semantic scan.
            if len(staged_ids) >= max(limit * 4, 64):
                where_clauses.append("e.unit_rowid IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(staged_ids))
                was_staged = True

        def _score_vectors(
            clauses: Sequence[str], q_params: Sequence[object]
        ) -> list[tuple[float, int]]:
            vec_sql = f"""
                SELECT e.unit_rowid, e.norm, e.vec
                FROM unit_embeddings AS e
                JOIN indexed_units AS u ON u.unit_rowid = e.unit_rowid
                WHERE {' AND '.join(clauses)}
            """
            out: list[tuple[float, int]] = []
            for row in conn.execute(vec_sql, q_params):
                sim = cosine_similarity(
                    query_vec,
                    bytes(row["vec"]),
                    float(row["norm"]),
                    query_norm=query_norm,
                )
                if sim > 0.0:
                    out.append((sim, int(row["unit_rowid"])))
            return out

        scored_sem = _score_vectors(where_clauses, params)
        if was_staged and not scored_sem:
            # Partially embedded corpus: staged lexical hits had no embeddings, retry full scan.
            scored_sem = _score_vectors(base_where, base_params)

        if not scored_sem:
            return lexical_fallback()

        top_sem = heapq.nlargest(candidate_limit, scored_sem, key=lambda pair: pair[0])

        hits_by_id: dict[int, FastSearchHit] = {h.unit_rowid: h for h in lex_hits}
        missing_sem_ids = [uid for _, uid in top_sem if uid not in hits_by_id]
        if missing_sem_ids:
            id_placeholders = ",".join("?" for _ in missing_sem_ids)
            meta_rows = conn.execute(
                f"""
                SELECT
                    u.unit_rowid, u.doc_id, u.relpath, u.title, u.layer, u.source_type,
                    u.tier, u.updated_at, u.role, u.processed_text, f.logical_id
                FROM indexed_units AS u
                LEFT JOIN indexed_files AS f ON f.relpath = u.relpath
                WHERE u.unit_rowid IN ({id_placeholders})
                """,
                missing_sem_ids,
            ).fetchall()
            for r in meta_rows:
                uid = int(r["unit_rowid"])
                hits_by_id[uid] = FastSearchHit(
                    unit_rowid=uid,
                    doc_id=str(r["doc_id"]),
                    relpath=str(r["relpath"]),
                    title=str(r["title"]),
                    layer=str(r["layer"]),
                    source_type=str(r["source_type"]),
                    tier=str(r["tier"]),
                    updated_at=str(r["updated_at"]),
                    role=str(r["role"]) if r["role"] is not None else None,
                    score=0.0,
                    snippet=_make_semantic_snippet(str(r["processed_text"])),
                    logical_id=str(r["logical_id"]) if r["logical_id"] is not None else None,
                )

        lex_rank = {hit.unit_rowid: idx + 1 for idx, hit in enumerate(lex_hits)}
        sem_rank = {uid: idx + 1 for idx, (_, uid) in enumerate(top_sem)}
        all_ids = set(lex_rank) | set(sem_rank)

        fused: list[FastSearchHit] = []
        for uid in all_ids:
            base = hits_by_id.get(uid)
            if base is None:
                continue
            rrf_score = 0.0
            if uid in lex_rank:
                rrf_score += 1.0 / (rrf_k + lex_rank[uid])
            if uid in sem_rank:
                rrf_score += 1.0 / (rrf_k + sem_rank[uid])
            boost = recency_boost(base.updated_at)
            final_score = rrf_score * (1.0 + recency_weight * boost)
            fused.append(replace(base, score=final_score))

        fused.sort(key=lambda h: h.doc_id)
        fused.sort(key=lambda h: h.updated_at, reverse=True)
        fused.sort(key=lambda h: h.score, reverse=True)
        return _dedupe_hits(_apply_status_multipliers(conn, fused))[:limit]


def load_scan_from_index(vault_dir: Path, spec: QuerySpec) -> ScanResult | None:
    """Fast read-only path loading a `ScanResult` from `<meta_dir>/search.sqlite` if present."""
    paths = resolve_existing_vault_paths(vault_dir)
    db_path = paths.meta_dir / "search.sqlite"
    if not db_path.is_file():
        return None
    # Index stores units with default stripping flags; fall back for custom extraction flags.
    if not spec.extraction.strip_tool_blocks or spec.extraction.strip_code_blocks:
        return None

    try:
        conn = _connect_index_db(db_path, readonly=True)
    except sqlite3.Error:
        return None

    try:
        meta_row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'schema_version'"
        ).fetchone()
        if meta_row is None or str(meta_row["value"]) != _SCHEMA_VERSION:
            return None

        allowed_subdirs = (
            set(spec.scope.include_archive_subdirs)
            if spec.scope.include_archive_subdirs
            else None
        )
        allowed_tiers = set(spec.scope.tiers)
        since = spec.scope.since
        until = spec.scope.until

        layers_to_load: list[DocLayer] = ["archive"]
        if spec.scope.include_context:
            layers_to_load.append("context")
        if spec.scope.include_exports:
            layers_to_load.append("exports")

        layer_ph = ",".join("?" for _ in layers_to_load)
        file_rows = conn.execute(
            f"""
            SELECT relpath, layer, size_bytes, doc_id, logical_id, source_subdir,
                   title, signal_tier, created_at, updated_at
            FROM indexed_files
            WHERE layer IN ({layer_ph})
            ORDER BY relpath ASC
            """,
            layers_to_load,
        ).fetchall()

        # Filter archive files and collapse logical_id dupes identically to `_scan_archive_layer`.
        archive_no_lid: list[sqlite3.Row] = []
        archive_by_lid: dict[str, sqlite3.Row] = {}
        logical_dupes_collapsed = 0
        context_rows: list[sqlite3.Row] = []
        export_rows: list[sqlite3.Row] = []

        for row in file_rows:
            layer = str(row["layer"])
            if layer == "archive":
                subdir = str(row["source_subdir"])
                if allowed_subdirs is not None and subdir not in allowed_subdirs:
                    continue
                tier = str(row["signal_tier"])
                if tier not in allowed_tiers:
                    continue
                created_at = str(row["created_at"])
                updated_at = str(row["updated_at"])
                if not _passes_date_bounds(
                    since_ts=updated_at,
                    until_ts=created_at,
                    since=since,
                    until=until,
                ):
                    continue
                lid = str(row["logical_id"]) if row["logical_id"] is not None else None
                if lid is None:
                    archive_no_lid.append(row)
                elif lid not in archive_by_lid:
                    archive_by_lid[lid] = row
                else:
                    logical_dupes_collapsed += 1
                    prev = archive_by_lid[lid]
                    if (
                        str(row["updated_at"]),
                        int(row["size_bytes"]),
                        str(row["relpath"]),
                    ) > (
                        str(prev["updated_at"]),
                        int(prev["size_bytes"]),
                        str(prev["relpath"]),
                    ):
                        archive_by_lid[lid] = row
            elif layer == "context":
                updated_at = str(row["updated_at"])
                if not _passes_date_bounds(
                    since_ts=updated_at,
                    until_ts=updated_at,
                    since=since,
                    until=until,
                ):
                    continue
                context_rows.append(row)
            elif layer == "exports":
                export_rows.append(row)

        archive_winners = sorted(
            [*archive_no_lid, *archive_by_lid.values()],
            key=lambda r: str(r["relpath"]),
        )
        ordered_file_rows = [*archive_winners, *context_rows, *export_rows]
        docs_scanned = len(ordered_file_rows)
        selected_relpaths = [str(r["relpath"]) for r in ordered_file_rows]

        pool_totals: PoolTotals | None = None
        prefilter = _build_scan_prefilter(spec.matching)
        if prefilter is not None and selected_relpaths:
            doc_expr, term_expr = prefilter
            # CROSS JOIN pins the FTS5 match as the outer loop.
            fts_join = (
                "FROM units_fts CROSS JOIN indexed_units AS u ON u.unit_rowid = units_fts.rowid "
                "WHERE units_fts MATCH ?"
            )
            matched = {
                str(r["relpath"])
                for r in conn.execute(
                    f"SELECT DISTINCT u.relpath {fts_join} AND u.layer IN ({layer_ph})",
                    [doc_expr, *layers_to_load],
                )
            }
            totals_row = conn.execute(
                "SELECT COUNT(*) AS units, COALESCE(SUM(dl), 0) AS tokens FROM indexed_units "
                "WHERE relpath IN (SELECT value FROM json_each(?))",
                (json.dumps(selected_relpaths),),
            ).fetchone()
            skipped = [rel for rel in selected_relpaths if rel not in matched]
            extra_texts: tuple[str, ...] = ()
            if skipped and term_expr != doc_expr:
                # Skipped docs can still hold a booster, or one of several required anchors.
                extra_texts = tuple(
                    str(r["processed_text"])
                    for r in conn.execute(
                        f"SELECT u.processed_text {fts_join} "
                        "AND u.relpath IN (SELECT value FROM json_each(?))",
                        (term_expr, json.dumps(skipped)),
                    )
                )
            pool_totals = PoolTotals(
                unit_count=int(totals_row["units"]),
                token_count=int(totals_row["tokens"]),
                extra_texts=extra_texts,
            )
            ordered_file_rows = [r for r in ordered_file_rows if str(r["relpath"]) in matched]
            selected_relpaths = [str(r["relpath"]) for r in ordered_file_rows]

        units_by_relpath: dict[str, list[QueryUnit]] = {}
        if selected_relpaths:
            unit_rows = conn.execute(
                """
                SELECT relpath, doc_id, unit_idx, layer, role, heading, processed_text,
                       raw_char_count, code_char_count, has_table, list_item_count, has_heading
                FROM indexed_units
                WHERE relpath IN (SELECT value FROM json_each(?))
                ORDER BY relpath ASC, unit_idx ASC
                """,
                (json.dumps(selected_relpaths),),
            ).fetchall()
            for u in unit_rows:
                rel = str(u["relpath"])
                doc_id = str(u["doc_id"])
                uidx = int(u["unit_idx"])
                units_by_relpath.setdefault(rel, []).append(
                    QueryUnit(
                        unit_id=f"{doc_id}#{uidx}",
                        doc_id=doc_id,
                        layer=cast(UnitLayer, str(u["layer"])),
                        unit_index=uidx,
                        speaker=str(u["role"]) if u["role"] is not None else None,
                        heading=str(u["heading"]),
                        text=str(u["processed_text"]),
                        raw_char_count=int(u["raw_char_count"]),
                        code_char_count=int(u["code_char_count"]),
                        has_table=bool(u["has_table"]),
                        list_item_count=int(u["list_item_count"]),
                        has_subheading=bool(u["has_heading"]),
                    )
                )

        statuses: dict[str, str] = (
            {
                str(r["relpath"]): str(r["status"])
                for r in conn.execute("SELECT relpath, status FROM doc_status")
            }
            if _has_doc_status(conn)
            else {}
        )
        all_docs: list[ScannedDoc] = []
        for row in ordered_file_rows:
            rel = str(row["relpath"])
            all_docs.append(
                ScannedDoc(
                    doc_id=str(row["doc_id"]),
                    logical_id=str(row["logical_id"]) if row["logical_id"] is not None else None,
                    layer=cast(DocLayer, str(row["layer"])),
                    source_subdir=str(row["source_subdir"]),
                    relpath=rel,
                    title=str(row["title"]),
                    signal_tier=cast(SignalTier, str(row["signal_tier"])),
                    created_at=str(row["created_at"]),
                    updated_at=str(row["updated_at"]),
                    units=units_by_relpath.get(rel, []),
                    doc_status=statuses.get(rel, ""),
                )
            )

        claims: list[ScannedClaim] = []
        malformed_claims_skipped = 0
        if spec.scope.include_claims:
            m_row = conn.execute(
                "SELECT value FROM index_meta WHERE key = 'malformed_claims_skipped'"
            ).fetchone()
            if m_row is not None:
                malformed_claims_skipped = int(str(m_row["value"]))

            claim_rows = conn.execute(
                """
                SELECT
                    c.claim_id, c.doc_id, c.source_archive, c.subject, c.kind,
                    c.statement, c.evidence_quote, c.entities_json, c.timestamp, c.confidence,
                    u.heading, u.processed_text, u.raw_char_count, u.code_char_count,
                    u.has_table, u.list_item_count, u.has_heading
                FROM indexed_claims AS c
                JOIN indexed_units AS u ON u.unit_rowid = c.unit_rowid
                ORDER BY c.unit_rowid ASC
                """
            ).fetchall()

            for cr in claim_rows:
                source_archive = str(cr["source_archive"])
                norm_source = source_archive.replace("\\", "/").lstrip("/")
                if allowed_subdirs is not None and norm_source.startswith("10_archive/"):
                    rest = norm_source[len("10_archive/") :]
                    subdir = rest.split("/", 1)[0]
                    if subdir not in allowed_subdirs:
                        continue
                ts = str(cr["timestamp"])
                if not _passes_date_bounds(
                    since_ts=ts,
                    until_ts=ts,
                    since=since,
                    until=until,
                ):
                    continue
                claim_id = str(cr["claim_id"])
                doc_id = str(cr["doc_id"])
                entities_raw = json.loads(str(cr["entities_json"]))
                entities = [str(e) for e in entities_raw] if isinstance(entities_raw, list) else []
                claims.append(
                    ScannedClaim(
                        claim_id=claim_id,
                        doc_id=doc_id,
                        source_archive=source_archive,
                        subject=str(cr["subject"]),
                        kind=str(cr["kind"]),
                        statement=str(cr["statement"]),
                        evidence_quote=str(cr["evidence_quote"]),
                        entities=entities,
                        timestamp=ts,
                        confidence=float(cr["confidence"]),
                        unit=QueryUnit(
                            unit_id=f"claim:{claim_id}",
                            doc_id=doc_id,
                            layer="claims",
                            unit_index=0,
                            speaker=None,
                            heading=str(cr["heading"]),
                            text=str(cr["processed_text"]),
                            raw_char_count=int(cr["raw_char_count"]),
                            code_char_count=int(cr["code_char_count"]),
                            has_table=bool(cr["has_table"]),
                            list_item_count=int(cr["list_item_count"]),
                            has_subheading=bool(cr["has_heading"]),
                        ),
                    )
                )

        units_scanned = (
            pool_totals.unit_count
            if pool_totals is not None
            else sum(len(doc.units) for doc in all_docs)
        )
        return ScanResult(
            vault_root=paths.root,
            meta_dir_name=paths.meta_dir.name,
            docs=all_docs,
            claims=claims,
            docs_scanned=docs_scanned,
            units_scanned=units_scanned,
            claims_scanned=len(claims),
            malformed_claims_skipped=malformed_claims_skipped,
            logical_dupes_collapsed=logical_dupes_collapsed,
            pool_totals=pool_totals,
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()
