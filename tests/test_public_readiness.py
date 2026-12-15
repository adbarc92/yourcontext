"""Frozen oracle tests verifying public open-source readiness and zero personal leakage."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PERSONAL_MARKERS: tuple[str, ...] = (
    "barclay",
    "nexus",
    "majorprojects",
    "35.6 gb",
    "35.83 gb",
    "privatevault",
    "c:\\users",
    "e:\\",
    "rtx 3080",
)


def test_public_files_exist_and_pyproject_metadata_is_complete() -> None:
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "Permission is hereby granted" in license_text

    security_text = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "127.0.0.1" in security_text
    assert "trust_env=False" in security_text
    assert "read-only" in security_text.lower()

    contrib_text = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "SourceAdapter" in contrib_text
    assert "pytest" in contrib_text

    arch_text = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    for term in ("triage", "ingest", "tier", "extract", "synthesize", "export", "claims.jsonl"):
        assert term in arch_text.lower()

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert "license" in project
    assert project.get("keywords")
    assert project.get("classifiers")
    assert project.get("urls")


def test_public_docs_contain_zero_personal_references() -> None:
    public_files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "LICENSE",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "docs" / "architecture.md",
        REPO_ROOT / "docs" / "export-guides.md",
        REPO_ROOT / "docs" / "llm-setup.md",
        REPO_ROOT / "pyproject.toml",
    ]
    for path in public_files:
        content_lower = path.read_text(encoding="utf-8").lower()
        for marker in FORBIDDEN_PERSONAL_MARKERS:
            assert marker not in content_lower, (
                f"Personal marker {marker!r} leaked into {path.name}"
            )
        assert "ctxvault" not in content_lower, (
            f"Stale working name 'ctxvault' found in {path.name}"
        )
        assert "ctx-vault" not in content_lower, (
            f"Stale working name 'ctx-vault' found in {path.name}"
        )


def test_readme_covers_demo_guided_run_chatgpt_cross_platform_and_models() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    lower = readme.lower()
    assert "yourcontext demo" in lower
    assert "yourcontext run" in lower
    assert "yourcontext status" in lower
    assert "chatgpt" in lower
    assert "claude" in lower
    assert "lm studio" in lower
    assert "ollama" in lower
    assert "llama-server" in lower
    assert "macos" in lower or "linux" in lower
    assert "vram" in lower
