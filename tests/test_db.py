import sqlite3
from pathlib import Path

from yourcontext.db import ManifestDB, ManifestEntry, StateDB, TriageRun


def test_manifest_db_round_trip_and_wal_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "manifest.sqlite"
    db = ManifestDB(db_path)
    try:
        db.init_schema()
        run_id = db.start_run(["C:/fake/input"])
        entries = [
            ManifestEntry(
                entry_id="e1",
                run_id=run_id,
                input_root="C:/fake/input",
                relpath="a.md",
                container_relpath=None,
                is_zip_member=False,
                extension=".md",
                size_bytes=100,
                sha256="abc123",
                mtime_iso="2026-01-01T00:00:00Z",
                adapter_bucket="document",
                is_noise_dir=False,
                is_duplicate=False,
                duplicate_of_sha256=None,
                token_estimate=28,
                warning=None,
            ),
            ManifestEntry(
                entry_id="e2",
                run_id=run_id,
                input_root="C:/fake/input",
                relpath="copy/a.md",
                container_relpath=None,
                is_zip_member=False,
                extension=".md",
                size_bytes=100,
                sha256="abc123",
                mtime_iso="2026-01-01T00:00:00Z",
                adapter_bucket="document",
                is_noise_dir=False,
                is_duplicate=True,
                duplicate_of_sha256="abc123",
                token_estimate=28,
                warning=None,
            ),
        ]
        db.insert_entries(entries)
        db.finish_run(
            TriageRun(
                run_id=run_id,
                started_at="2026-01-01T00:00:00Z",
                finished_at="2026-01-01T00:01:00Z",
                input_roots_json='["C:/fake/input"]',
                total_entries=2,
                total_bytes=200,
                unique_bytes=100,
                duplicate_bytes=100,
                warning_count=0,
            )
        )

        latest = db.latest_run()
        assert latest is not None
        assert latest.run_id == run_id
        assert latest.unique_bytes == 100
        assert latest.duplicate_bytes == 100

        loaded = db.iter_entries(run_id)
        assert len(loaded) == 2
        assert loaded[0].entry_id == "e1"
        assert loaded[1].is_duplicate is True
        assert loaded[1].duplicate_of_sha256 == "abc123"
    finally:
        db.close()

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        assert {"triage_runs", "manifest_entries", "superseded_sources"}.issubset(tables)


def test_state_db_initializes_checkpoint_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    db = StateDB(db_path)
    try:
        db.init_schema()
    finally:
        db.close()

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        assert {"extraction_checkpoints", "synthesis_runs"}.issubset(tables)
