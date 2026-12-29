"""Exercise the public snapshot checker against isolated Git indexes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check_public_snapshot.py"
PATTERNS = "YOURCONTEXT_PRIVATE_PATTERNS"
CANARY = "Quartz" + "Finch87"


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Keep Git writes in the temporary repository even when invoked from a hook.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        PATTERNS,
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    return tmp_path


def _track(root: Path, name: str, content: str) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-f", "--", name], cwd=root, check=True)


def _scan(root: Path, patterns: str = "") -> subprocess.CompletedProcess[str]:
    assert CHECKER.is_file()
    env = os.environ.copy()
    if patterns:
        env[PATTERNS] = patterns
    return subprocess.run(
        [sys.executable, str(CHECKER)], cwd=root, env=env, capture_output=True, text=True
    )


def _assert_rejected(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "Traceback" not in output
    assert CANARY.casefold() not in output.casefold()


def _homes(user: str) -> list[str]:
    return [
        "\\".join(("C:", "Users", user, "notes.md")),
        "/".join(("C:", "Users", user, "notes.md")),
        "/".join(("", "home", user, "notes.md")),
        "/".join(("", "Users", user, "notes.md")),
    ]


def test_demo_paths_and_untracked_local_notes_are_safe(snapshot: Path) -> None:
    _track(snapshot, "README.md", "\n".join(_homes("demo-user")))
    (snapshot / "local.md").write_text(_homes(CANARY)[0], encoding="utf-8")
    result = _scan(snapshot)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("home", _homes(CANARY))
def test_checker_scans_its_own_readiness_tests(snapshot: Path, home: str) -> None:
    _track(snapshot, "tests/test_public_readiness.py", f"# {home}\n")
    _assert_rejected(_scan(snapshot))


def test_internal_artifact_rejected_even_with_empty_contents(snapshot: Path) -> None:
    _track(snapshot, "docs/work-" + "graph.json", "{}")
    _assert_rejected(_scan(snapshot))


def test_private_regex_scans_arbitrary_extensions_without_echoing(snapshot: Path) -> None:
    _track(snapshot, "archive/notes.unusual", f"Private note for {CANARY}\n")
    assert _scan(snapshot, "absent-pattern").returncode == 0
    rule = CANARY[:-2].lower() + r"\d{2}"
    result = _scan(snapshot, "absent-pattern\n" + rule)
    _assert_rejected(result)
    assert rule not in (result.stdout + result.stderr).casefold()


def test_invalid_private_regex_fails_closed_without_echoing(snapshot: Path) -> None:
    _track(snapshot, "README.md", "Safe text")
    _assert_rejected(_scan(snapshot, "valid\n" + CANARY + "["))


def test_non_git_directory_fails_closed(snapshot: Path) -> None:
    _assert_rejected(_scan(snapshot))
