"""Frozen oracle tests verifying public release readiness and zero personal leakage."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import typer
import typer.core
import typer.main

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PERSONAL_MARKERS: tuple[str, ...] = (
    "barclay",
    "nexus",
    "majorprojects",
    "llm-suite",
    "ytpipe",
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
    assert project["license"] == {"text": "MIT"}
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


def test_design_specs_and_plans_contain_zero_internal_leaks() -> None:
    superpowers_dir = REPO_ROOT / "docs" / "superpowers"
    if not superpowers_dir.exists():
        return
    paths = sorted(superpowers_dir.rglob("*.md"))
    assert paths
    for path in paths:
        content_lower = path.read_text(encoding="utf-8").lower()
        for marker in (*FORBIDDEN_PERSONAL_MARKERS, "e:/"):
            assert marker not in content_lower, (
                f"Internal marker {marker!r} leaked into {path.relative_to(REPO_ROOT)}"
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


# ---------------------------------------------------------------------------
# `yourcontext query` surface: docs, source, fixtures, and share-safe outputs
# ---------------------------------------------------------------------------

# Identity markers that must never appear anywhere in source or tests. Generic drive
# prefixes (`c:\users`, `e:\`) are excluded here only because the query redaction tests
# legitimately use synthetic Windows paths as canaries; docs and src still forbid them.
IDENTITY_MARKERS: tuple[str, ...] = tuple(
    m for m in FORBIDDEN_PERSONAL_MARKERS if m not in ("c:\\users", "e:\\")
)

_QUERY_ANCHOR = "zephyrquill"
_QUERY_TITLE_CANARY = "QUERY_TITLE_CANARY_DO_NOT_SHARE"
_QUERY_FILENAME = "query_filename_canary.md"
_QUERY_DOC_ID = "doc_query_id_canary"


def _query_cli_long_flags() -> list[str]:
    from yourcontext.cli import app

    group = typer.main.get_command(app)
    assert isinstance(group, typer.core.TyperGroup)
    command = group.commands["query"]
    return [
        opt
        for param in command.params
        if param.param_type_name == "option"
        for opt in param.opts
        if opt.startswith("--")
    ]


def test_query_docs_cover_every_shipped_flag_and_share_safe_guarantees() -> None:
    flags = _query_cli_long_flags()
    assert "--vault" in flags
    assert "--terms" in flags

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    arch = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")

    assert "| `yourcontext query" in readme, "query missing from the stage-by-stage CLI table"
    for doc_name, text in (("README.md", readme), ("docs/architecture.md", arch)):
        assert "yourcontext query" in text, f"`yourcontext query` undocumented in {doc_name}"
        for flag in flags:
            assert f"`{flag}" in text or f" {flag}" in text, (
                f"Shipped `query` flag {flag} is undocumented in {doc_name}"
            )
        for term in (
            ".private.md",
            ".share-safe.md",
            ".manifest.json",
            "90_review/extracts/",
            "[REDACTED_PATH]",
            "[DOC-###]",
            "loopback",
        ):
            assert term in text, f"{term!r} missing from `query` docs in {doc_name}"


def test_cli_help_text_does_not_advertise_stale_ctxvault_name() -> None:
    from yourcontext.cli import app

    group = typer.main.get_command(app)
    assert isinstance(group, typer.core.TyperGroup)
    query_vault_help = next(
        param.help or ""
        for param in group.commands["query"].params
        if isinstance(param, typer.core.TyperOption) and "--vault" in param.opts
    )
    assert "yourcontext vault" in query_vault_help
    assert "ctxvault" not in query_vault_help.lower()

    for name, command in group.commands.items():
        assert "ctxvault" not in (command.help or "").lower(), f"`{name}` help says ctxvault"
        for param in command.params:
            if isinstance(param, typer.core.TyperOption):
                assert "ctxvault" not in (param.help or "").lower(), (
                    f"`{name} {param.opts[0]}` help advertises ctxvault"
                )


def test_query_source_and_tests_contain_zero_personal_references() -> None:
    src_files = sorted(
        p
        for p in (REPO_ROOT / "src").rglob("*")
        if p.is_file() and p.suffix in {".py", ".html", ".md", ".toml", ".yaml"}
    )
    assert any(p.parent.name == "query" for p in src_files)
    for path in src_files:
        content_lower = path.read_text(encoding="utf-8").lower()
        for marker in FORBIDDEN_PERSONAL_MARKERS:
            assert marker not in content_lower, (
                f"Personal marker {marker!r} leaked into {path.relative_to(REPO_ROOT)}"
            )

    this_file = Path(__file__).resolve()
    test_files = sorted(p for p in (REPO_ROOT / "tests").rglob("*.py") if p != this_file)
    assert any(p.name.startswith("test_query_") for p in test_files)
    for path in test_files:
        content_lower = path.read_text(encoding="utf-8").lower()
        for marker in IDENTITY_MARKERS:
            assert marker not in content_lower, (
                f"Personal marker {marker!r} leaked into {path.relative_to(REPO_ROOT)}"
            )


def _seed_synthetic_query_vault(vault: Path) -> None:
    from yourcontext.models import render_frontmatter_doc
    from yourcontext.vault import init_vault

    init_vault(vault, use_git=False)
    doc_path = vault / "10_archive" / "anthropic-chats" / _QUERY_FILENAME
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": _QUERY_DOC_ID,
        "logical_id": None,
        "source_type": "anthropic_chat",
        "source_hash": f"sha256:{_QUERY_DOC_ID}",
        "source_relpath": _QUERY_FILENAME,
        "created_at": "2026-04-12T11:55:00Z",
        "updated_at": "2026-04-12T12:00:00Z",
        "title": _QUERY_TITLE_CANARY,
        "signal_tier": "A",
        "token_estimate": 80,
    }
    body = (
        "## Human (2026-04-12T11:55:00Z)\n\n"
        "What did we decide about pricing?\n\n"
        "## Assistant (2026-04-12T12:00:00Z)\n\n"
        f"The {_QUERY_ANCHOR} decisions:\n\n"
        f"- {_QUERY_ANCHOR} pricing stays flat; email fixture.owner@example.com.\n"
        f"- {_QUERY_ANCHOR} notes live in C:\\Users\\fixture-user\\Documents\\plan.md "
        "and /home/fixture-user/notes.md.\n"
        f"- {_QUERY_ANCHOR} callback https://example.com/cb?token=abc123def456 "
        "uses key sk-fixture0123456789abcdef.\n"
        f"- {_QUERY_ANCHOR} exports sit in /tmp/fixture-export/secret.txt and "
        "/Volumes/FixtureDrive/notes.md; docs at https://example.com/tmp/page.\n\n"
        f"| Plan | {_QUERY_ANCHOR} cost |\n"
        "| --- | --- |\n"
        "| Basic | $5 |\n"
    )
    doc_path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")

    # Unrelated filler docs give BM25 a realistic corpus so the anchor term is selective.
    filler_topics = ("sourdough starter", "tomato soil", "maple joinery", "bike gears")
    for idx, topic in enumerate(filler_topics):
        filler = vault / "10_archive" / "documents" / f"filler_{idx}.md"
        filler.parent.mkdir(parents=True, exist_ok=True)
        filler_meta = {**meta, "id": f"doc_filler_{idx}", "title": f"Filler {idx}"}
        filler.write_text(
            render_frontmatter_doc(filler_meta, f"# Filler {idx}\n\nNotes about {topic}.\n"),
            encoding="utf-8",
        )


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_query_share_safe_outputs_leak_no_vault_structure_or_pii(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from yourcontext.cli import app

    vault = tmp_path / "vault"
    _seed_synthetic_query_vault(vault)
    archive_before = _tree_bytes(vault / "10_archive")
    runner = CliRunner()

    res = runner.invoke(
        app, ["query", "--vault", str(vault), "--terms", _QUERY_ANCHOR, "--slug", "oracle"]
    )
    assert res.exit_code == 0, res.output

    out_dir = vault / "90_review" / "extracts" / "oracle"
    assert (out_dir / "oracle.private.md").is_file()
    share_safe = (out_dir / "oracle.share-safe.md").read_text(encoding="utf-8")
    manifest_raw = (out_dir / "oracle.manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_raw)
    assert manifest["docs_in_share_safe"] == 1
    assert "[DOC-001]" in share_safe

    for placeholder in (
        "[REDACTED_PATH]",
        "[REDACTED_EMAIL]",
        "[REDACTED_QUERY]",
        "[REDACTED_SECRET]",
    ):
        assert placeholder in share_safe, f"{placeholder} not applied in share-safe output"

    forbidden = (
        str(vault),
        vault.as_posix(),
        str(tmp_path),
        "10_archive",
        _QUERY_FILENAME,
        _QUERY_DOC_ID,
        _QUERY_TITLE_CANARY,
        "fixture.owner@example.com",
        "fixture-user",
        "token=abc123def456",
        "sk-fixture0123456789abcdef",
        "/tmp/fixture-export",
        "/Volumes/FixtureDrive",
        "secret.txt",
        "2026-04-12",  # default month grain coarsens day-level timestamps
    )
    for text_name, text in (("share-safe", share_safe), ("manifest", manifest_raw)):
        for needle in forbidden:
            assert needle not in text, f"{needle!r} leaked into query {text_name} output"
    # Unix-root segments inside web URLs are not mistaken for local paths.
    assert "https://example.com/tmp/page" in share_safe

    # K1: non-loopback endpoints are refused before any output is written.
    bad = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            _QUERY_ANCHOR,
            "--slug",
            "oracle-cloud",
            "--local-llm",
            "--allow-llm-fallback",
            "--base-url",
            "https://api.example.com/v1",
        ],
    )
    assert bad.exit_code == 2
    assert not (vault / "90_review" / "extracts" / "oracle-cloud").exists()

    # Read-only: the query never mutates archived sources.
    assert _tree_bytes(vault / "10_archive") == archive_before


def test_scripts_and_top_level_docs_contain_zero_personal_references() -> None:
    extra_markers = (*FORBIDDEN_PERSONAL_MARKERS, "c:/users", "e:/")
    targets = [
        *(REPO_ROOT / "scripts").rglob("*.py"),
        *(REPO_ROOT / "docs").glob("*.md"),
    ]
    assert targets
    for path in sorted(targets):
        if not path.is_file():
            continue
        content_lower = path.read_text(encoding="utf-8").lower()
        for marker in extra_markers:
            assert marker not in content_lower, (
                f"Personal marker {marker!r} leaked into {path.relative_to(REPO_ROOT)}"
            )
