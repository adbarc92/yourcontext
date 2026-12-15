from pathlib import Path

from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app

runner = CliRunner()


def test_cli_init_triage_and_doctor_end_to_end(
    synthetic_corpus: Path,
    mock_openai_server: MockOpenAIServer,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "private-vault"

    init_res = runner.invoke(app, ["init", str(vault), "--no-git", "--raw-mode", "hardlink"])
    assert init_res.exit_code == 0, init_res.output
    assert (vault / ".yourcontext" / "config.toml").is_file()

    triage_res = runner.invoke(app, ["triage", str(synthetic_corpus), "--vault", str(vault)])
    assert triage_res.exit_code == 0, triage_res.output
    assert (vault / "90_review" / "triage-report.md").is_file()
    assert (vault / "90_review" / "triage-stats-safe.md").is_file()
    assert "triage-stats-safe.md" in triage_res.output

    doctor_res = runner.invoke(
        app,
        ["doctor", "--vault", str(vault), "--base-url", mock_openai_server.base_url],
    )
    assert doctor_res.exit_code == 0, doctor_res.output
    assert "qwen3-14b" in doctor_res.output


def test_cli_doctor_refuses_non_loopback_url() -> None:
    res = runner.invoke(app, ["doctor", "--base-url", "https://api.openai.com/v1"])
    assert res.exit_code != 0
    assert "loopback" in res.output.lower()


def test_cli_triage_does_not_wrap_long_report_paths(
    synthetic_corpus: Path,
    tmp_path: Path,
) -> None:
    deep_vault = (
        tmp_path
        / "very_long_directory_segment_one_for_wrap_test"
        / "very_long_directory_segment_two_for_wrap_test"
        / "private-vault"
    )
    init_res = runner.invoke(app, ["init", str(deep_vault), "--no-git"])
    assert init_res.exit_code == 0, init_res.output
    assert "resolutions.yaml" in init_res.output

    triage_res = runner.invoke(app, ["triage", str(synthetic_corpus), "--vault", str(deep_vault)])
    assert triage_res.exit_code == 0, triage_res.output
    assert str((deep_vault / "90_review" / "triage-report.md").resolve()) in triage_res.output
    assert str((deep_vault / "90_review" / "triage-stats-safe.md").resolve()) in triage_res.output
