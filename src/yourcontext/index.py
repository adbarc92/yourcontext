"""Persistent incremental SQLite FTS5 search index for yourcontext and ctxvault vaults."""

from __future__ import annotations

import heapq
import json
import math
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal, cast

import httpx
from pydantic import BaseModel

from yourcontext.embeddings import (
    DEFAULT_BASE_URL,
    LocalEmbeddingClient,
    cosine_similarity,
    pack_vector,
    recency_boost,
)
from yourcontext.llm import LlmClientError
from yourcontext.models import SignalTier
from yourcontext.query.scanner import (
    _CONTEXT_MARKER_LINE_RE,
    DocLayer,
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
from yourcontext.query.spec import QuerySpec
from yourcontext.security import validate_loopback_url
from yourcontext.vault import VaultPaths, resolve_existing_vault_paths

_SCHEMA_VERSION = "1"
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TURN_TS_RE = re.compile(r"\(([^)\n]+)\)\s*$")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:\*)?")

_SCHEMA_SQL = """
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

DROP TRIGGER IF EXISTS indexed_units_ad;
CREATE TRIGGER indexed_units_ad AFTER DELETE ON indexed_units BEGIN
    INSERT INTO units_fts(units_fts, rowid, title, processed_text)
    VALUES ('delete', old.unit_rowid, old.title, old.processed_text);
    DELETE FROM unit_embeddings WHERE unit_rowid = old.unit_rowid;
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
        scored.append(
            FastSearchHit(
                unit_rowid=hit.unit_rowid,
                doc_id=hit.doc_id,
                relpath=hit.relpath,
                title=hit.title,
                layer=hit.layer,
                source_type=hit.source_type,
                tier=hit.tier,
                updated_at=hit.updated_at,
                role=hit.role,
                score=new_score,
                snippet=hit.snippet,
            )
        )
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


def _extract_turn_ts(heading: str) -> str:
    if "(" not in heading:
        return ""
    match = _TURN_TS_RE.search(heading)
    return match.group(1).strip() if match is not None else ""


def _build_fts5_query(query_text: str, *, operator: Literal["AND", "OR"] = "AND") -> str | None:
    """Escape arbitrary user text into a safe FTS5 MATCH expression."""
    raw_tokens = _FTS_TOKEN_RE.findall(query_text)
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


def _collect_vault_files(paths: VaultPaths) -> dict[str, tuple[str, Path]]:
    """Discover all indexable files across archive, context, exports, and claims."""
    discovered: dict[str, tuple[str, Path]] = {}

    if paths.archive_dir.is_dir():
        subdirs = sorted(
            (p for p in paths.archive_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
        )
        for subdir in subdirs:
            for md_path in sorted(
                (p for p in subdir.rglob("*.md") if p.is_file()),
                key=lambda p: p.relative_to(paths.root).as_posix(),
            ):
                rel = md_path.relative_to(paths.root).as_posix()
                discovered[rel] = ("archive", md_path)

    if paths.context_dir.is_dir():
        for md_path in sorted(
            (p for p in paths.context_dir.rglob("*.md") if p.is_file()),
            key=lambda p: p.relative_to(paths.root).as_posix(),
        ):
            rel = md_path.relative_to(paths.root).as_posix()
            discovered[rel] = ("context", md_path)

    if paths.exports_dir.is_dir():
        for md_path in sorted(
            (p for p in paths.exports_dir.glob("*.md") if p.is_file()),
            key=lambda p: p.relative_to(paths.root).as_posix(),
        ):
            rel = md_path.relative_to(paths.root).as_posix()
            discovered[rel] = ("exports", md_path)

    if paths.claims_path.is_file():
        rel = paths.claims_path.relative_to(paths.root).as_posix()
        discovered[rel] = ("claims", paths.claims_path)

    return discovered


class SearchIndex:
    """Persistent incremental SQLite FTS5 search index stored at `<meta_dir>/search.sqlite`."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir.resolve()
        self.paths = resolve_existing_vault_paths(self.vault_dir)
        self.db_path = self.paths.meta_dir / "search.sqlite"
        self._conn: sqlite3.Connection | None = None
        self._conn_readonly: bool = False

    def _get_conn(self, *, readonly: bool = False) -> sqlite3.Connection:
        if self._conn is not None and self._conn_readonly and not readonly:
            self.close()
        if self._conn is None:
            self._conn = _connect_index_db(self.db_path, readonly=readonly)
            self._conn_readonly = readonly
            if not readonly:
                with self._conn:
                    self._conn.executescript(_SCHEMA_SQL)
                    self._conn.execute(
                        "INSERT OR REPLACE INTO index_meta(key, value) "
                        "VALUES ('schema_version', ?)",
                        (_SCHEMA_VERSION,),
                    )
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def sync(self, vault_dir: Path | None = None) -> IndexSyncStats:
        """Incrementally sync `10_archive/`, `20_context/`, `30_exports/`, and `claims.jsonl`."""
        t0 = time.perf_counter()
        if vault_dir is not None:
            resolved = vault_dir.resolve()
            if resolved != self.vault_dir:
                self.close()
                self.vault_dir = resolved
                self.paths = resolve_existing_vault_paths(self.vault_dir)
                self.db_path = self.paths.meta_dir / "search.sqlite"

        conn = self._get_conn(readonly=False)
        discovered = _collect_vault_files(self.paths)

        files_added = 0
        files_updated = 0
        files_removed = 0
        files_unchanged = 0
        malformed_claims_skipped: int | None = None

        prev_iso = conn.isolation_level
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing: dict[str, tuple[int, int, str]] = {
                str(row["relpath"]): (
                    int(row["mtime_ns"]),
                    int(row["size_bytes"]),
                    str(row["layer"]),
                )
                for row in conn.execute(
                    "SELECT relpath, mtime_ns, size_bytes, layer FROM indexed_files"
                )
            }
            removed_paths = sorted(set(existing.keys()) - set(discovered.keys()))

            for relpath in removed_paths:
                layer = existing[relpath][2]
                if layer == "claims":
                    conn.execute("DELETE FROM indexed_claims")
                    malformed_claims_skipped = 0
                conn.execute("DELETE FROM indexed_units WHERE relpath = ?", (relpath,))
                conn.execute("DELETE FROM indexed_files WHERE relpath = ?", (relpath,))
                files_removed += 1

            for relpath, (layer, file_path) in discovered.items():
                st = file_path.stat()
                mtime_ns = st.st_mtime_ns
                size_bytes = st.st_size

                prev = existing.get(relpath)
                if prev is not None and prev[0] == mtime_ns and prev[1] == size_bytes:
                    files_unchanged += 1
                    continue

                if prev is not None:
                    files_updated += 1
                else:
                    files_added += 1

                if layer == "claims":
                    conn.execute("DELETE FROM indexed_claims")
                conn.execute("DELETE FROM indexed_units WHERE relpath = ?", (relpath,))

                if layer == "claims":
                    malformed_claims_skipped = self._index_claims_file(
                        conn, relpath, file_path, mtime_ns, size_bytes
                    )
                else:
                    self._index_markdown_file(
                        conn,
                        relpath=relpath,
                        layer=cast(DocLayer, layer),
                        file_path=file_path,
                        mtime_ns=mtime_ns,
                        size_bytes=size_bytes,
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

        units_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_units").fetchone()
        claims_row = conn.execute("SELECT COUNT(*) AS c FROM indexed_claims").fetchone()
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
    ) -> None:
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

        segmented = _segment_doc_for_index(doc_id=doc_id, layer=layer, body=body)
        if not segmented:
            return

        rows: list[tuple[object, ...]] = []
        for unit, raw_sec in segmented:
            dl = len(_TOKEN_RE.findall(unit.text.lower()))
            code_heavy = (
                1
                if unit.raw_char_count > 0 and (unit.code_char_count / unit.raw_char_count) > 0.40
                else 0
            )
            rows.append(
                (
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
                relpath, doc_id, unit_idx, layer, title, role, turn_ts, heading,
                text, processed_text, dl, raw_char_count, code_char_count,
                has_table, has_list, list_item_count, has_heading, code_heavy,
                tier, source_type, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    def _index_claims_file(
        self,
        conn: sqlite3.Connection,
        relpath: str,
        file_path: Path,
        mtime_ns: int,
        size_bytes: int,
    ) -> int:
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
        cur = conn.cursor()
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                claim = _fast_parse_claim(line)
                if claim is None:
                    malformed_skipped += 1
                    continue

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
                    unit_index=0,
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

                cur.execute(
                    """
                    INSERT INTO indexed_units (
                        relpath, doc_id, unit_idx, layer, title, role, turn_ts, heading,
                        text, processed_text, dl, raw_char_count, code_char_count,
                        has_table, has_list, list_item_count, has_heading, code_heavy,
                        tier, source_type, created_at, updated_at
                    ) VALUES (
                        ?, ?, 0, 'claims', ?, NULL, '', ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, 'A', ?, ?, ?
                    )
                    """,
                    (
                        relpath,
                        claim.doc_id,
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
                    ),
                )
                unit_rowid = int(cur.lastrowid or 0)
                cur.execute(
                    """
                    INSERT OR REPLACE INTO indexed_claims (
                        claim_id, doc_id, source_archive, subject, kind, statement,
                        evidence_quote, entities_json, timestamp, confidence, unit_rowid
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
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
                    ),
                )
        return malformed_skipped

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

        fts_expr = _build_fts5_query(query_text, operator="AND")
        if fts_expr is None:
            return []

        conn = self._get_conn(readonly=True)
        hits = self._run_fts_query(
            conn,
            fts_expr=fts_expr,
            layers=layers,
            tiers=tiers,
            source_types=source_types,
            since=since,
            until=until,
            limit=limit,
        )
        if not hits:
            or_expr = _build_fts5_query(query_text, operator="OR")
            if or_expr is not None and or_expr != fts_expr:
                hits = self._run_fts_query(
                    conn,
                    fts_expr=or_expr,
                    layers=layers,
                    tiers=tiers,
                    source_types=source_types,
                    since=since,
                    until=until,
                    limit=limit,
                )
        return hits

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
        where_clauses = ["units_fts MATCH ?"]
        params: list[object] = [fts_expr]

        layer_placeholders = ",".join("?" for _ in layers)
        where_clauses.append(f"u.layer IN ({layer_placeholders})")
        params.extend(layers)

        tier_placeholders = ",".join("?" for _ in tiers)
        where_clauses.append(f"u.tier IN ({tier_placeholders})")
        params.extend(tiers)

        if source_types:
            st_placeholders = ",".join("?" for _ in source_types)
            where_clauses.append(f"u.source_type IN ({st_placeholders})")
            params.extend(source_types)

        if since is not None:
            where_clauses.append("(u.updated_at = '' OR substr(u.updated_at, 1, 10) >= ?)")
            params.append(since)

        if until is not None:
            where_clauses.append(
                "(u.created_at = '' OR substr(u.created_at, 1, 10) <= ?)"
            )
            params.append(until)

        params.append(limit)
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
                -bm25(units_fts, 3.0, 1.0) AS score,
                snippet(units_fts, 1, '[', ']', '...', 24) AS snippet
            FROM units_fts
            JOIN indexed_units AS u ON u.unit_rowid = units_fts.rowid
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25(units_fts, 3.0, 1.0) ASC, u.updated_at DESC, u.doc_id ASC
            LIMIT ?
        """
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

        return [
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
                snippet=str(r["snippet"] or ""),
            )
            for r in rows
        ]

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
        endpoint = base_url if base_url is not None else DEFAULT_BASE_URL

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
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        if embed_info is None or int(embed_info["c"]) <= 0:
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        stored_model_id = str(embed_info["model_id"])
        endpoint = base_url if base_url is not None else DEFAULT_BASE_URL
        try:
            with LocalEmbeddingClient(
                base_url=endpoint,
                model=model or stored_model_id,
                timeout_seconds=10.0,
            ) as client:
                query_vecs = client.embed_texts([query_text], batch_size=1)
                active_model_id = client.resolve_model()
        except (LlmClientError, httpx.HTTPError, OSError):
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        if not query_vecs or not query_vecs[0]:
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        query_vec = query_vecs[0]
        query_dims = len(query_vec)
        query_norm = math.sqrt(float(math.sumprod(query_vec, query_vec)))
        if query_norm <= 0.0:
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        where_clauses = ["e.dims = ?", "e.model_id = ?"]
        params: list[object] = [query_dims, active_model_id]

        layer_placeholders = ",".join("?" for _ in layers)
        where_clauses.append(f"u.layer IN ({layer_placeholders})")
        params.extend(layers)

        tier_placeholders = ",".join("?" for _ in tiers)
        where_clauses.append(f"u.tier IN ({tier_placeholders})")
        params.extend(tiers)

        if source_types:
            st_placeholders = ",".join("?" for _ in source_types)
            where_clauses.append(f"u.source_type IN ({st_placeholders})")
            params.extend(source_types)

        if since is not None:
            where_clauses.append("(u.updated_at = '' OR substr(u.updated_at, 1, 10) >= ?)")
            params.append(since)

        if until is not None:
            where_clauses.append("(u.created_at = '' OR substr(u.created_at, 1, 10) <= ?)")
            params.append(until)

        vec_sql = f"""
            SELECT e.unit_rowid, e.norm, e.vec
            FROM unit_embeddings AS e
            JOIN indexed_units AS u ON u.unit_rowid = e.unit_rowid
            WHERE {' AND '.join(where_clauses)}
        """
        scored_sem: list[tuple[float, int]] = []
        for row in conn.execute(vec_sql, params):
            sim = cosine_similarity(
                query_vec,
                bytes(row["vec"]),
                float(row["norm"]),
                query_norm=query_norm,
            )
            if sim > 0.0:
                scored_sem.append((sim, int(row["unit_rowid"])))

        if not scored_sem:
            return _apply_recency_fallback(
                lex_hits, limit=limit, recency_weight=recency_weight
            )

        top_sem = heapq.nlargest(candidate_limit, scored_sem, key=lambda pair: pair[0])

        hits_by_id: dict[int, FastSearchHit] = {h.unit_rowid: h for h in lex_hits}
        missing_sem_ids = [uid for _, uid in top_sem if uid not in hits_by_id]
        if missing_sem_ids:
            id_placeholders = ",".join("?" for _ in missing_sem_ids)
            meta_rows = conn.execute(
                f"""
                SELECT
                    unit_rowid, doc_id, relpath, title, layer, source_type,
                    tier, updated_at, role, processed_text
                FROM indexed_units
                WHERE unit_rowid IN ({id_placeholders})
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
            fused.append(
                FastSearchHit(
                    unit_rowid=base.unit_rowid,
                    doc_id=base.doc_id,
                    relpath=base.relpath,
                    title=base.title,
                    layer=base.layer,
                    source_type=base.source_type,
                    tier=base.tier,
                    updated_at=base.updated_at,
                    role=base.role,
                    score=final_score,
                    snippet=base.snippet,
                )
            )

        fused.sort(key=lambda h: h.doc_id)
        fused.sort(key=lambda h: h.updated_at, reverse=True)
        fused.sort(key=lambda h: h.score, reverse=True)
        return fused[:limit]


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
        selected_relpaths = {str(r["relpath"]) for r in ordered_file_rows}

        units_by_relpath: dict[str, list[QueryUnit]] = {}
        if selected_relpaths:
            unit_rows = conn.execute(
                f"""
                SELECT relpath, doc_id, unit_idx, layer, role, heading, processed_text,
                       raw_char_count, code_char_count, has_table, list_item_count, has_heading
                FROM indexed_units
                WHERE layer IN ({layer_ph})
                ORDER BY relpath ASC, unit_idx ASC
                """,
                layers_to_load,
            ).fetchall()
            for u in unit_rows:
                rel = str(u["relpath"])
                if rel not in selected_relpaths:
                    continue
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

        units_scanned = sum(len(doc.units) for doc in all_docs)
        return ScanResult(
            vault_root=paths.root,
            meta_dir_name=paths.meta_dir.name,
            docs=all_docs,
            claims=claims,
            docs_scanned=len(all_docs),
            units_scanned=units_scanned,
            claims_scanned=len(claims),
            malformed_claims_skipped=malformed_claims_skipped,
            logical_dupes_collapsed=logical_dupes_collapsed,
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()
