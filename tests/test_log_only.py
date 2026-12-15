"""Tests verifying `--log-only` prevents private paths, filenames, and chat leaks on stdout."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app

runner = CliRunner()


def test_log_only_hides_canary_paths_filenames_and_chat_content_across_pipeline(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    secret_dir_name = "SECRET_CLIENT_ACME_FOLDER"
    secret_file_name = "PRIVATE_DIARY_CANARY.md"
    secret_chat_text = "SUPER_SECRET_CHAT_CONTENT_NEVER_LEAK_12345"

    src = tmp_path / secret_dir_name
    src.mkdir()
    (src / secret_file_name).write_text(
        f"# Personal Note\n\n{secret_chat_text}\n", encoding="utf-8"
    )
    (src / "CLAUDE.md").write_text(
        f"# Rules\n\n{secret_chat_text}\n", encoding="utf-8"
    )

    vault = tmp_path / "SECRET_VAULT_NAME"
    canaries = (secret_dir_name, secret_file_name, secret_chat_text, "SECRET_VAULT_NAME")

    def _assert_zero_leaks(output: str) -> dict[str, Any]:
        for canary in canaries:
            assert canary not in output, f"Canary {canary!r} leaked to console output: {output!r}"
        lines = [ln for ln in output.splitlines() if ln.strip()]
        assert len(lines) == 1, f"Expected single JSON summary line, got: {output!r}"
        parsed = json.loads(lines[0])
        assert isinstance(parsed, dict)
        return parsed

    # 1. init --log-only
    r_init = runner.invoke(
        app, ["--log-only", "init", str(vault), "--no-git", "--raw-mode", "copy"]
    )
    assert r_init.exit_code == 0, r_init.output
    assert _assert_zero_leaks(r_init.output)["ok"] is True

    # 2. triage --log-only
    r_triage = runner.invoke(app, ["triage", str(src), "--vault", str(vault), "--log-only"])
    assert r_triage.exit_code == 0, r_triage.output
    t_data = _assert_zero_leaks(r_triage.output)
    assert t_data["ok"] is True
    assert t_data["total_entries"] == 2

    # 3. ingest --log-only
    r_ingest = runner.invoke(app, ["ingest", "--vault", str(vault), "--log-only"])
    assert r_ingest.exit_code == 0, r_ingest.output
    i_data = _assert_zero_leaks(r_ingest.output)
    assert i_data["ok"] is True
    assert i_data["docs_written"] == 2

    # 4. tier --log-only
    r_tier = runner.invoke(app, ["tier", "--vault", str(vault), "--near-dedupe", "--log-only"])
    assert r_tier.exit_code == 0, r_tier.output
    tier_data = _assert_zero_leaks(r_tier.output)
    assert tier_data["ok"] is True
    assert tier_data["total_docs"] == 2

    # 5. extract --log-only
    def _responder(_req: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "claims": [
                {
                    "subject": "Preferences",
                    "subject_kind": "preferences",
                    "kind": "rule",
                    "statement": secret_chat_text,
                    "entities": [],
                    "confidence": 0.9,
                }
            ]
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    mock_openai_server.chat_responder = _responder
    r_ext = runner.invoke(
        app,
        [
            "extract",
            "--vault",
            str(vault),
            "--tiers",
            "A",
            "--base-url",
            mock_openai_server.base_url,
            "--log-only",
        ],
    )
    assert r_ext.exit_code == 0, r_ext.output
    ext_data = _assert_zero_leaks(r_ext.output)
    assert ext_data["ok"] is True
    assert ext_data["claims_extracted"] >= 1

    # 6. synthesize --log-only
    r_syn = runner.invoke(app, ["synthesize", "--vault", str(vault), "--no-llm", "--log-only"])
    assert r_syn.exit_code == 0, r_syn.output
    assert _assert_zero_leaks(r_syn.output)["ok"] is True

    # 7. export --log-only
    r_exp = runner.invoke(app, ["export", "--vault", str(vault), "--format", "all", "--log-only"])
    assert r_exp.exit_code == 0, r_exp.output
    assert _assert_zero_leaks(r_exp.output)["ok"] is True

    # 8. status --log-only
    r_stat = runner.invoke(app, ["status", "--vault", str(vault), "--log-only"])
    assert r_stat.exit_code == 0, r_stat.output
    stat_data = _assert_zero_leaks(r_stat.output)
    assert stat_data["ok"] is True
    assert stat_data["archive_docs"] == 2

    # 9. Verify detailed logs WERE written inside <vault>/.yourcontext/logs/
    log_files = list((vault / ".yourcontext" / "logs").glob("*.log"))
    assert len(log_files) >= 6

    # 10. Error path under --log-only MUST NOT leak path or private text in exception message
    bad_path = tmp_path / "SECRET_MISSING_INPUT_999"
    r_err = runner.invoke(app, ["triage", str(bad_path), "--vault", str(vault), "--log-only"])
    assert r_err.exit_code == 1
    assert "SECRET_MISSING_INPUT_999" not in r_err.output
    err_data = _assert_zero_leaks(r_err.output)
    assert err_data["ok"] is False
    assert err_data["error_type"] == "FileNotFoundError"

    # 11. End-to-end `yourcontext run --log-only --skip-llm` on a fresh vault
    vault_run = tmp_path / "SECRET_RUN_VAULT"
    r_run = runner.invoke(
        app,
        [
            "run",
            str(src),
            "--vault",
            str(vault_run),
            "--no-git",
            "--skip-llm",
            "--log-only",
        ],
    )
    assert r_run.exit_code == 0, r_run.output
    assert "SECRET_RUN_VAULT" not in r_run.output
    run_data = _assert_zero_leaks(r_run.output)
    assert run_data["ok"] is True
    assert run_data["docs_written"] == 2
    assert list((vault_run / ".yourcontext" / "logs").glob("run-*.log"))
