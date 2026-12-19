"""Deterministic edge cases using synthetic exports and small exhaustive input domains."""

from __future__ import annotations

import json
import zipfile
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from io import BytesIO
from itertools import permutations, product
from pathlib import Path

import pytest
from typer.testing import CliRunner

from yourcontext import triage
from yourcontext.adapters import normalize_timestamp
from yourcontext.adapters.chatgpt import _linear_branch
from yourcontext.adapters.claude_code import is_claude_code_jsonl_stream
from yourcontext.cli import app
from yourcontext.db import ManifestDB
from yourcontext.extract import _compact_claims_file
from yourcontext.ingest import run_ingest
from yourcontext.logging_utils import emit_safe_metrics
from yourcontext.models import Claim, parse_frontmatter_doc, render_frontmatter_doc
from yourcontext.reports import _sanitize_extension, _sanitize_warning, write_triage_reports
from yourcontext.review_api import _load_claims_by_id
from yourcontext.synthesize import _load_claims, _sanitize_llm_markdown
from yourcontext.tier import _find_near_duplicates, classify_tier, run_tier
from yourcontext.vault import VaultPaths, init_vault

ROOTS = (
    "C:\\Users\\",
    "E:\\",
    "\\\\host\\share\\",
    "/Users/",
    "/home/",
    "/tmp/",
    "/var/",
    "/Volumes/",
)
URL = "https://example.test/Users/Zo%C3%AB/home/a/tmp/b/var/c/Volumes/d?q=C:/Users/a#here"
STAMP = "2024-01-01T00:00:00Z"


@pytest.fixture
def vault(tmp_path: Path) -> VaultPaths:
    return init_vault(tmp_path / "vault", use_git=False, raw_mode="reference")


@pytest.mark.parametrize("root", ROOTS)
def test_absolute_paths_stay_out_of_safe_fields(
    root: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for user, sep, quote in product(("Zoë", "小林", "A B"), ("/", "\\"), ("", "'", '"')):
        path = f"{root}{user}{sep}my notes.md"
        assert triage._is_zip_slip(path)
        assert not triage._is_zip_slip(f"relative/{user}{sep}my notes.md")
        value = f"{quote}{path}{quote}"
        for sanitize, expected in (
            (_sanitize_extension, "(other)"),
            (_sanitize_warning, "other_warning"),
        ):
            clean = sanitize(value)
            assert clean == expected
            assert sanitize(clean) == clean
        emit_safe_metrics("triage", ok=True, metrics={"count": 1, "detail": value})
        assert json.loads(capsys.readouterr().out) == {"command": "triage", "ok": True, "count": 1}


def test_short_private_text_is_not_a_status_token(capsys: pytest.CaptureFixture[str]) -> None:
    """# BUG_FOUND: logging_utils.py:51 accepts free text as a short status token."""
    emit_safe_metrics(
        "init", ok=True, metrics={"raw_mode": "copy", "detail": "Email zoë@example.test"}
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["raw_mode"] == "copy"
    assert "detail" not in payload


def test_safe_report_invariant_under_private_path_changes(
    tmp_path: Path, vault: VaultPaths
) -> None:
    reports = []
    for name in ("Zoë Private", "小林 Secret"):
        archive = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for root in ROOTS:
                zf.writestr(f"{root}{name}/note.MD", "sensitive")
            zf.writestr(f"folder/{name}.private_ext", "extra")
        summary = triage.run_triage([archive], vault.root)
        assert summary.warning_count == len(ROOTS)
        with closing(ManifestDB(vault.manifest_db_path)) as db:
            local, safe = write_triage_reports(db, vault.root, summary)
        assert name in local.read_text(encoding="utf-8")
        text = safe.read_text(encoding="utf-8")
        assert f"| `zip_slip` | {len(ROOTS)} |" in text
        assert f"| `.md` | {len(ROOTS)} |" in text
        assert "`(other)`" in text
        for private in (name, "note.MD", "private_ext", "sensitive", "host/share", str(tmp_path)):
            assert private.casefold() not in text.casefold()
        reports.append(text)
    assert reports[0] == reports[1]


@pytest.mark.parametrize(
    "url", (URL, "http://example.test/tmp/a%20b?next=/home/user", "https://example.test/E:/var/x")
)
def test_markdown_sanitizer_preserves_urls_and_is_idempotent(url: str) -> None:
    link = f"[source]({url})"
    raw = (
        '<think>"/Users/Zoë/my notes"</think>\n'
        f"<!-- yourcontext:begin -->{link}<!-- yourcontext:end -->"
    )
    cleaned = _sanitize_llm_markdown(raw)
    assert cleaned == link
    assert _sanitize_llm_markdown(cleaned) == cleaned


def test_timestamp_normalization_is_independent_of_offset() -> None:
    instant = datetime(2024, 1, 1, microsecond=999999, tzinfo=UTC)
    for minutes in range(-12 * 60, 14 * 60 + 1, 15):
        local = instant.astimezone(timezone(timedelta(minutes=minutes)))
        assert normalize_timestamp(local.isoformat()) == STAMP
    assert normalize_timestamp(instant.replace(tzinfo=None).isoformat()) == STAMP
    for value in (STAMP, 1704067200, 1704067200000):
        assert normalize_timestamp(value) == STAMP
    for missing in (None, "", "  ", False, "not a date"):
        assert normalize_timestamp(missing, STAMP) == STAMP
        assert normalize_timestamp(missing) == "1970-01-01T00:00:00Z"


def test_chatgpt_branch_ranking_is_independent_of_mapping_order() -> None:
    nodes = {
        "root": {"children": ["z", "a", "b"], "message": {"create_time": 100}},
        "z": {"parent": "root", "message": {}},
        "a": {"id": "a", "parent": "root", "message": {"create_time": 0}},
        "b": {"id": "b", "parent": "root", "message": {"create_time": 0}},
    }
    for order in permutations(nodes):
        mapping = {key: nodes[key] for key in order}
        for current, expected in ((None, "b"), ("missing", "b"), ("a", "a")):
            branch = _linear_branch({"mapping": mapping, "current_node": current})
            assert branch == [nodes["root"], nodes[expected]]


def test_empty_archives_produce_no_index_rows(tmp_path: Path, vault: VaultPaths) -> None:
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w"):
        pass
    empty_json = tmp_path / "conversations.json"
    empty_json.write_bytes(b"\xef\xbb\xbf[]")
    summary = triage.run_triage([empty_json, empty_zip], vault.root)
    assert (summary.total_entries, summary.warning_count) == (2, 0)
    result = run_ingest(vault.root)
    assert (result.errors, result.docs_written) == (0, 0)
    tiers = run_tier(vault.root, near_dedupe=True)
    assert tiers.tier_counts == {"A": 0, "B": 0, "C": 0}
    assert tiers.near_duplicate_pairs == 0
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        assert db.list_archive_docs() == []


def test_malformed_exports_do_not_swallow_valid_turns(tmp_path: Path, vault: VaultPaths) -> None:
    archive = tmp_path / "export.zip"
    first = {
        "type": "user",
        "sessionId": "abc",
        "text": f"left\u2028{URL}\u2029right",
        "timestamp": "2024-01-01T00:00:00",
    }
    last = {"type": "assistant", "text": "réponse", "timestamp": "2024-01-01T02:30:00+03:00"}
    lines = [
        "{bad",
        json.dumps(first, ensure_ascii=False),
        "",
        "null",
        '{"broken":',
        json.dumps(last),
    ]
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("bad/conversations.json", b'[{"uuid":')
        zf.writestr(r"mixed\子/turns.jsonl", "\r\n".join(lines))
    triage.run_triage([archive], vault.root)
    result = run_ingest(vault.root)
    assert (result.entries_scanned, result.docs_written, result.errors) == (2, 1, 0)
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        (row,) = db.list_archive_docs()
    assert row.source_relpath == "export.zip::mixed/子/turns.jsonl"
    assert (row.logical_id, row.message_count) == ("claude_code_session:abc", 2)
    assert (row.created_at, row.updated_at) == ("2023-12-31T23:30:00Z", STAMP)
    body = (vault.archive_dir / row.archive_relpath).read_text(encoding="utf-8")
    assert body.index(first["text"]) < body.index(last["text"])
    assert "broken" not in body


def test_jsonl_detection_does_not_require_a_final_newline() -> None:
    """# BUG_FOUND: adapters/claude_code.py:49 treats a short final record as oversized."""
    record = b'{"type":"user","message":{"content":"one turn"}}'
    assert is_claude_code_jsonl_stream(BytesIO(record + b"\n"))
    assert is_claude_code_jsonl_stream(BytesIO(record))


@pytest.fixture
def export_dates(tmp_path: Path, vault: VaultPaths) -> dict[str, tuple[str, str]]:
    archive = tmp_path / "times.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("conversations.json", date_time=(2020, 5, 1, 12, 0, 0))
        zf.writestr(info, '[{"uuid":"missing"},{"uuid":"dated","created_at":1704067200.5}]')
    triage.run_triage([archive], vault.root)
    run_ingest(vault.root)
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        return {
            row.logical_id: (row.created_at, row.updated_at)
            for row in db.list_archive_docs()
            if row.logical_id
        }


def test_missing_dates_use_zip_member_time(export_dates: dict[str, tuple[str, str]]) -> None:
    assert export_dates["anthropic_chat:missing"] == ("2020-05-01T12:00:00Z",) * 2


def test_fractional_unix_timestamp_in_streamed_export(
    export_dates: dict[str, tuple[str, str]],
) -> None:
    """# BUG_FOUND: adapters/anthropic.py:48 yields Decimal, ignored by normalize_timestamp."""
    assert export_dates["anthropic_chat:dated"] == (STAMP, STAMP)


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_id_rank_survives_incremental_ingest(
    tmp_path: Path, vault: VaultPaths, reverse: bool
) -> None:
    # Each candidate wins one more tie-breaker: count, UTC update time, body size, path.
    snapshots = [
        ("newest", "2025-01-01", ["long " * 80]),
        ("older", "2024-01-01T03:00:00+04:00", ["a", "long " * 80]),
        ("short", STAMP, ["a", "b"]),
        ("a", "2024-01-01T00:00:00", ["a", "loser!"]),
        ("z", "2023-12-31T19:00:00-05:00", ["a", "winner"]),
    ]
    if reverse:
        snapshots.reverse()
    for name, updated, texts in snapshots:
        path = tmp_path / f"{name}.zip"
        chat = {
            "uuid": "same",
            "created_at": "2023-01-01",
            "updated_at": updated,
            "chat_messages": [{"sender": "human", "text": text} for text in texts],
        }
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("conversations.json", json.dumps([chat]))
        summary = triage.run_triage([path], vault.root)
        assert run_ingest(vault.root, run_id=summary.run_id).errors == 0
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        (row,) = db.list_archive_docs()
        superseded = db.list_superseded_sources("anthropic_chat:same")
    assert (row.message_count, row.updated_at) == (2, STAMP)
    assert row.source_relpath == "z.zip::conversations.json"
    assert len(superseded) == 4
    assert all(item[1] == row.doc_id for item in superseded)
    (archived,) = vault.archive_dir.rglob("*.md")
    assert "winner" in archived.read_text(encoding="utf-8")


@pytest.fixture(params=["\u2028", "\u2029"], ids=["line-separator", "paragraph-separator"])
def claim_log(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, list[Claim]]:
    """A literal Unicode separator in the final update after malformed and ordinary lines."""
    path = tmp_path / "claims.jsonl"
    old = Claim(
        id="a",
        doc_id="doc",
        chunk_idx=0,
        source_archive="doc.md",
        subject="Notes",
        subject_kind="topic",
        kind="topic_note",
        statement="obsolete",
        confidence=0.8,
        extracted_at=STAMP,
        model_id="synthetic",
        prompt_version="v1",
    )
    replacement = old.model_copy(update={"statement": f"first{request.param}second"})
    other = old.model_copy(update={"id": "b", "statement": "untouched"})
    lines = [
        other.model_dump_json(),
        old.model_dump_json(),
        "{bad",
        "",
        json.dumps(replacement.model_dump(), ensure_ascii=False),
    ]
    path.write_bytes("\r\n".join(lines).encode("utf-8"))
    return path, [replacement, other]


def test_review_indexes_last_valid_claim(claim_log: tuple[Path, list[Claim]]) -> None:
    path, expected = claim_log
    assert _load_claims_by_id(path) == {claim.id: claim for claim in expected}


def test_synthesis_loads_latest_claim_in_id_order(claim_log: tuple[Path, list[Claim]]) -> None:
    """# BUG_FOUND: synthesize.py:242 drops a valid JSONL update and loads a stale claim."""
    path, expected = claim_log
    assert _load_claims(path) == expected


def test_compaction_preserves_latest_claim(claim_log: tuple[Path, list[Claim]]) -> None:
    """# BUG_FOUND: extract.py:121 splits inside strings and discards the latest claim."""
    path, expected = claim_log
    _compact_claims_file(path, replaced_chunks=set(), fresh_claims={})
    with path.open(encoding="utf-8") as stream:
        assert [Claim.model_validate_json(line) for line in stream] == expected


@pytest.mark.parametrize(
    "source", ["document", "anthropic_chat", "chatgpt_chat", "gemini_chat", "claude_code_session"]
)
def test_inclusive_tier_b_token_bounds_and_overrides(source: str) -> None:
    for limit in (20, 21, 250_000):
        for tokens, ocr, truncated in product(
            (0, 19, 20, 21, limit - 1, limit, limit + 1), (False, True), (False, True)
        ):
            body = "[Truncated: original file exceeded inline text limit]" if truncated else "body"
            actual = classify_tier(
                source_type=source,
                token_estimate=tokens,
                needs_ocr=ocr,
                body_text=body,
                max_tier_b_tokens=limit,
            )
            expected = "B" if 20 <= tokens <= limit and not (ocr or truncated) else "C"
            assert actual == expected, (tokens, limit, ocr, truncated)


def test_duplicate_ranking_breaks_similarity_ties_by_id() -> None:
    candidates = [
        ("a", "a.md", frozenset({1, 2})),
        ("b", "b.md", frozenset({1, 2, 3, 4})),
        ("c", "c.md", frozenset({1, 2, 3, 4})),
        ("d", "d.md", frozenset({4, 5})),
    ]
    pairs = _find_near_duplicates(candidates, threshold=0.5)
    assert [(p.doc_a_id, p.doc_b_id, p.similarity) for p in pairs] == [
        ("b", "c", 1.0),
        ("a", "b", 0.5),
        ("a", "c", 0.5),
    ]


def test_tier_index_queries_and_duplicate_report_are_stable(vault: VaultPaths) -> None:
    for doc_id, source in (
        ("z", "document"),
        ("m", "artifact"),
        ("b", "document"),
        ("x", "anthropic_memory"),
    ):
        md = vault.archive_dir / f"{doc_id}.md"
        meta = {"id": doc_id, "source_type": source, "created_at": STAMP, "updated_at": STAMP}
        md.write_text(
            render_frontmatter_doc(meta, "shared text with many words " * 10), encoding="utf-8"
        )
    reports = []
    for _ in range(2):
        result = run_tier(vault.root, near_dedupe=True, threshold=1.0)
        assert result.tier_counts == {"A": 1, "B": 2, "C": 1}
        assert result.near_duplicate_pairs == 3
        assert result.near_duplicate_report is not None
        reports.append(result.near_duplicate_report.read_bytes())
        with closing(ManifestDB(vault.manifest_db_path)) as db:
            rows = db.list_archive_docs()
            assert [row.doc_id for row in rows] == ["x", "b", "z", "m"]
            assert db.list_archive_docs(tiers=["B", "A", "B"]) == rows[:3]
            assert db.list_archive_docs(tiers=["unknown"]) == []
        for row in rows:
            doc = vault.archive_dir / row.archive_relpath
            metadata, _body = parse_frontmatter_doc(doc.read_text(encoding="utf-8"))
            assert metadata["signal_tier"] == row.signal_tier
            assert metadata["token_estimate"] == row.token_estimate
    assert reports[0] == reports[1]


def test_retiering_tracks_a_renamed_archive_file(vault: VaultPaths) -> None:
    """# BUG_FOUND: tier.py:240 only refreshes tier and tokens for an existing ID."""
    original = vault.archive_dir / "old.md"
    original.write_text(render_frontmatter_doc({"id": "doc"}, "body"), encoding="utf-8")
    run_tier(vault.root)
    renamed = original.rename(vault.archive_dir / "new.md")
    run_tier(vault.root)
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        (row,) = db.list_archive_docs()
    assert vault.archive_dir / row.archive_relpath == renamed


def _cli(*args: str, exit_code: int = 0) -> str:
    result = CliRunner().invoke(app, list(args), color=False)
    assert result.exit_code == exit_code, (result.output, result.exception)
    assert result.output.strip()
    assert "ctxvault" not in result.output.casefold()
    assert "ctx-vault" not in result.output.casefold()
    assert "Traceback" not in result.output
    return result.output


@pytest.mark.parametrize("command", ["", *(cmd.name for cmd in app.registered_commands)])
def test_cli_public_help(command: str) -> None:
    help_text = _cli(command, "--help") if command else _cli("--help")
    assert f"yourcontext {command}".strip() in help_text


def test_cli_guide_output_and_unknown_topic() -> None:
    assert "yourcontext" in _cli("guides", "chatgpt")
    assert "Unknown guide" in _cli("guides", "missing-topic", exit_code=1)


def test_cli_status_reflects_removal_of_the_last_indexed_doc(vault: VaultPaths) -> None:
    doc = vault.archive_dir / "only.md"
    meta = {"id": "only", "source_type": "claude_code_rules"}
    doc.write_text(render_frontmatter_doc(meta, "Rule"), encoding="utf-8")
    args = ("--vault", str(vault.root))
    for count in (1, 0):
        _cli("tier", *args)
        metrics = json.loads(_cli("status", *args, "--log-only"))
        assert (metrics["archive_docs"], metrics["tier_a"]) == (count, count)
        if count:
            doc.unlink()
    assert "yourcontext run" in _cli("status", *args)


@pytest.mark.parametrize(
    ("args", "hint"),
    [
        (["triage"], "input_paths"),
        (["triage", "input", "--workers", "0"], "--workers"),
        (["tier", "--threshold", "0.09"], "--threshold"),
        (["tier", "--threshold", "1.01"], "--threshold"),
        (["extract", "--limit", "-1"], "--limit"),
    ],
)
def test_cli_usage_errors_before_io(tmp_path: Path, args: list[str], hint: str) -> None:
    target = tmp_path / "absent"
    assert hint in _cli(*args, "--vault", str(target), exit_code=2)
    assert not target.exists()


@pytest.mark.parametrize("tiers", ["", " , , ", " A , x , b "])
def test_invalid_tier_selection_precedes_extraction(vault: VaultPaths, tiers: str) -> None:
    output = _cli("extract", "--vault", str(vault.root), "--tiers", tiers, exit_code=1)
    assert "--tiers" in output
    assert not vault.claims_path.exists()


def test_cli_missing_input_is_private_in_log_only_mode(tmp_path: Path, vault: VaultPaths) -> None:
    missing = tmp_path / "Zoë Private" / "missing.txt"
    args = ("triage", str(missing), "--vault", str(vault.root))
    assert "Input path does not exist" in _cli(*args, exit_code=1)
    output = _cli(*args, "--log-only", exit_code=1)
    assert json.loads(output) == {
        "command": "triage",
        "ok": False,
        "error_type": "FileNotFoundError",
    }
    with closing(ManifestDB(vault.manifest_db_path)) as db:
        assert db.latest_run() is None


def test_cli_unreadable_input_keeps_readable_sibling(
    tmp_path: Path, vault: VaultPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Permission bits alone cannot reliably deny a read on Windows or when running as root.
    blocked = tmp_path / "private_name.md"
    readable = tmp_path / "readable.md"
    blocked.write_bytes(b"secret")
    readable.write_bytes(b"ok")
    original = triage._hash_file_streaming

    def deny_one(path: Path) -> tuple[str, int, str]:
        if path == blocked:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(triage, "_hash_file_streaming", deny_one)
    output = _cli("triage", str(blocked), str(readable), "--vault", str(vault.root), "--log-only")
    metrics = json.loads(output)
    assert (metrics["ok"], metrics["total_entries"], metrics["warning_count"]) == (True, 2, 1)
    assert metrics["unique_bytes"] == 2
    safe = (vault.review_dir / "triage-stats-safe.md").read_text(encoding="utf-8")
    assert "unreadable_io" in safe
    assert blocked.name not in safe + output
    assert readable.name not in safe + output
