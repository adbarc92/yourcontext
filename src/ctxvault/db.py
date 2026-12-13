"""SQLite storage for triage manifests and extraction/synthesis checkpoints."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

AdapterBucket = Literal[
    "anthropic_export",
    "claude_code",
    "document",
    "artifact",
    "binary_asset",
    "archive_unpacked_later",
    "noise_dir",
    "unreadable",
]


@dataclass(frozen=True)
class ManifestEntry:
    """One discovered file or zip member recorded during Stage 0 triage."""

    entry_id: str
    run_id: str
    input_root: str
    relpath: str
    container_relpath: str | None
    is_zip_member: bool
    extension: str
    size_bytes: int
    sha256: str | None
    mtime_iso: str | None
    adapter_bucket: AdapterBucket
    is_noise_dir: bool
    is_duplicate: bool
    duplicate_of_sha256: str | None
    token_estimate: int
    warning: str | None


@dataclass(frozen=True)
class TriageRun:
    """Summary metadata for a single triage run."""

    run_id: str
    started_at: str
    finished_at: str | None
    input_roots_json: str
    total_entries: int
    total_bytes: int
    unique_bytes: int
    duplicate_bytes: int
    warning_count: int


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _connect_wal(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


class ManifestDB:
    """Wrapper around `.ctxvault/manifest.sqlite`."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn = _connect_wal(db_path)

    def close(self) -> None:
        self._conn.close()

    def init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS triage_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                input_roots_json TEXT NOT NULL,
                total_entries INTEGER NOT NULL DEFAULT 0,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                unique_bytes INTEGER NOT NULL DEFAULT 0,
                duplicate_bytes INTEGER NOT NULL DEFAULT 0,
                warning_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS manifest_entries (
                entry_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES triage_runs(run_id) ON DELETE CASCADE,
                input_root TEXT NOT NULL,
                relpath TEXT NOT NULL,
                container_relpath TEXT,
                is_zip_member INTEGER NOT NULL DEFAULT 0,
                extension TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT,
                mtime_iso TEXT,
                adapter_bucket TEXT NOT NULL,
                is_noise_dir INTEGER NOT NULL DEFAULT 0,
                is_duplicate INTEGER NOT NULL DEFAULT 0,
                duplicate_of_sha256 TEXT,
                token_estimate INTEGER NOT NULL DEFAULT 0,
                warning TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_manifest_run_id ON manifest_entries(run_id);
            CREATE INDEX IF NOT EXISTS idx_manifest_sha256 ON manifest_entries(sha256);
            CREATE INDEX IF NOT EXISTS idx_manifest_ext ON manifest_entries(extension);
            CREATE INDEX IF NOT EXISTS idx_manifest_bucket ON manifest_entries(adapter_bucket);

            CREATE TABLE IF NOT EXISTS superseded_sources (
                logical_id TEXT NOT NULL,
                canonical_doc_id TEXT NOT NULL,
                source_hash TEXT NOT NULL,
                source_relpath TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY (logical_id, source_hash)
            );
            """
        )
        self._conn.commit()

    def start_run(self, input_roots: list[str]) -> str:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        self._conn.execute(
            """
            INSERT INTO triage_runs (run_id, started_at, input_roots_json)
            VALUES (?, ?, ?)
            """,
            (run_id, _utc_now_iso(), json.dumps(input_roots)),
        )
        self._conn.commit()
        return run_id

    def finish_run(self, run: TriageRun) -> None:
        self._conn.execute(
            """
            UPDATE triage_runs
            SET finished_at = ?,
                input_roots_json = ?,
                total_entries = ?,
                total_bytes = ?,
                unique_bytes = ?,
                duplicate_bytes = ?,
                warning_count = ?
            WHERE run_id = ?
            """,
            (
                run.finished_at or _utc_now_iso(),
                run.input_roots_json,
                run.total_entries,
                run.total_bytes,
                run.unique_bytes,
                run.duplicate_bytes,
                run.warning_count,
                run.run_id,
            ),
        )
        self._conn.commit()

    def insert_entries(self, entries: Sequence[ManifestEntry]) -> None:
        if not entries:
            return
        self._conn.executemany(
            """
            INSERT INTO manifest_entries (
                entry_id, run_id, input_root, relpath, container_relpath,
                is_zip_member, extension, size_bytes, sha256, mtime_iso,
                adapter_bucket, is_noise_dir, is_duplicate, duplicate_of_sha256,
                token_estimate, warning
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    e.entry_id,
                    e.run_id,
                    e.input_root,
                    e.relpath,
                    e.container_relpath,
                    int(e.is_zip_member),
                    e.extension,
                    e.size_bytes,
                    e.sha256,
                    e.mtime_iso,
                    e.adapter_bucket,
                    int(e.is_noise_dir),
                    int(e.is_duplicate),
                    e.duplicate_of_sha256,
                    e.token_estimate,
                    e.warning,
                )
                for e in entries
            ],
        )
        self._conn.commit()

    def latest_run(self) -> TriageRun | None:
        row = self._conn.execute(
            """
            SELECT run_id, started_at, finished_at, input_roots_json,
                   total_entries, total_bytes, unique_bytes, duplicate_bytes, warning_count
            FROM triage_runs
            ORDER BY rowid DESC
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        return TriageRun(
            run_id=str(row["run_id"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
            input_roots_json=str(row["input_roots_json"]),
            total_entries=int(row["total_entries"]),
            total_bytes=int(row["total_bytes"]),
            unique_bytes=int(row["unique_bytes"]),
            duplicate_bytes=int(row["duplicate_bytes"]),
            warning_count=int(row["warning_count"]),
        )

    def iter_entries(self, run_id: str) -> list[ManifestEntry]:
        rows = self._conn.execute(
            """
            SELECT entry_id, run_id, input_root, relpath, container_relpath,
                   is_zip_member, extension, size_bytes, sha256, mtime_iso,
                   adapter_bucket, is_noise_dir, is_duplicate, duplicate_of_sha256,
                   token_estimate, warning
            FROM manifest_entries
            WHERE run_id = ?
            ORDER BY rowid ASC
            """,
            (run_id,),
        ).fetchall()
        return [
            ManifestEntry(
                entry_id=str(r["entry_id"]),
                run_id=str(r["run_id"]),
                input_root=str(r["input_root"]),
                relpath=str(r["relpath"]),
                container_relpath=(
                    str(r["container_relpath"]) if r["container_relpath"] is not None else None
                ),
                is_zip_member=bool(r["is_zip_member"]),
                extension=str(r["extension"]),
                size_bytes=int(r["size_bytes"]),
                sha256=str(r["sha256"]) if r["sha256"] is not None else None,
                mtime_iso=str(r["mtime_iso"]) if r["mtime_iso"] is not None else None,
                adapter_bucket=cast(AdapterBucket, str(r["adapter_bucket"])),
                is_noise_dir=bool(r["is_noise_dir"]),
                is_duplicate=bool(r["is_duplicate"]),
                duplicate_of_sha256=(
                    str(r["duplicate_of_sha256"]) if r["duplicate_of_sha256"] is not None else None
                ),
                token_estimate=int(r["token_estimate"]),
                warning=str(r["warning"]) if r["warning"] is not None else None,
            )
            for r in rows
        ]


class StateDB:
    """Wrapper around `.ctxvault/state.sqlite` for resumable LLM checkpoints."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn = _connect_wal(db_path)

    def close(self) -> None:
        self._conn.close()

    def init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS extraction_checkpoints (
                doc_id TEXT NOT NULL,
                chunk_idx INTEGER NOT NULL,
                prompt_version TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                claims_count INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (doc_id, chunk_idx, prompt_version, model_id)
            );

            CREATE TABLE IF NOT EXISTS synthesis_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                model_id TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                claims_processed INTEGER NOT NULL DEFAULT 0,
                conflicts_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._conn.commit()
