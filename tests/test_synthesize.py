"""Tests for Stage 3b split-ownership synthesis, aliases, resolutions, and conflicts."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import MockOpenAIServer
from yourcontext.models import Claim, parse_frontmatter_doc
from yourcontext.synthesize import DirtyContextError, run_synthesize
from yourcontext.vault import init_vault


def _make_claim(
    cid: str,
    *,
    subject: str,
    subject_kind: str,
    kind: str,
    statement: str,
    entities: list[str] | None = None,
    confidence: float = 0.9,
    valid_from: str | None = "2026-01-10",
    replaces_previous: bool = False,
) -> Claim:
    return Claim(
        id=cid,
        doc_id="doc_1",
        chunk_idx=0,
        source_archive="10_archive/claude-code/doc_1.md",
        subject=subject,
        subject_kind=subject_kind,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        statement=statement,
        entities=entities or [],
        confidence=confidence,
        valid_from=valid_from,
        replaces_previous=replaces_previous,
        evidence_quote=statement,
        extracted_at="2026-12-13T00:00:00Z",
        model_id="qwen3-14b",
        prompt_version="ext_test",
    )


def _write_claims(path: Path, claims: list[Claim]) -> None:
    path.write_text("\n".join(c.model_dump_json() for c in claims) + "\n", encoding="utf-8")


def _git_commit_all(repo: Path, msg: str) -> None:
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo, check=True, capture_output=True)


def test_synthesize_dirty_git_guard_and_split_ownership_preservation(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=True)

    # Seed manual file and mixed file with manual notes before first commit
    manual_file = paths.manual_context_dir / "principles.md"
    manual_text = (
        "---\n"
        "id: manual_principles\n"
        "kind: manual\n"
        "managed_by: human\n"
        "priority: 1\n"
        "export_targets: [claude, agents, bundle]\n"
        "summary: Human principles\n"
        "updated_at: '2026-12-13T00:00:00Z'\n"
        "source_claim_count: 0\n"
        "---\n\n"
        "# Principles\nNever touch this human file.\n"
    )
    manual_file.write_text(manual_text, encoding="utf-8")

    pref_file = paths.context_dir / "preferences.md"
    pref_file.write_text(
        "---\n"
        "id: ctx_preferences\n"
        "kind: preferences\n"
        "managed_by: mixed\n"
        "priority: 1\n"
        "export_targets:\n"
        "- claude\n"
        "summary: Prefs\n"
        "updated_at: '2026-01-01T00:00:00Z'\n"
        "source_claim_count: 0\n"
        "---\n\n"
        "<!-- manual:begin -->\n"
        "My hand-written intro MUST survive byte-for-byte.\n"
        "<!-- manual:end -->\n\n"
        "<!-- yourcontext:begin -->\n"
        "Old generated text to replace.\n"
        "<!-- yourcontext:end -->\n\n"
        "Trailing human footer MUST survive too.\n",
        encoding="utf-8",
    )

    _write_claims(
        paths.claims_path,
        [
            _make_claim(
                "clm_pref_1",
                subject="Preferences",
                subject_kind="preferences",
                kind="rule",
                statement="Use uv for all Python projects.",
                entities=["uv"],
            )
        ],
    )

    # Uncommitted changes in 20_context/ -> refused without --allow-dirty
    with pytest.raises(DirtyContextError):
        run_synthesize(vault, allow_dirty=False, use_llm=False)

    # Commit clean state -> synthesize succeeds
    _git_commit_all(vault, "initial vault state")
    summary = run_synthesize(vault, allow_dirty=False, use_llm=False)
    assert summary.claims_total == 1

    # Human manual file is untouched byte-for-byte
    assert manual_file.read_text(encoding="utf-8") == manual_text

    # Mixed file preserved manual blocks + human export_targets + replaced yourcontext block
    updated_pref = pref_file.read_text(encoding="utf-8")
    meta, body = parse_frontmatter_doc(updated_pref)
    assert meta["export_targets"] == ["claude"]
    assert "My hand-written intro MUST survive byte-for-byte." in body
    assert "Trailing human footer MUST survive too." in body
    assert "Old generated text to replace." not in body
    assert "Use [[uv]] for all Python projects." in body


def test_synthesize_aliases_resolutions_temporal_conflicts_and_threshold(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    # Human-owned aliases.yaml
    paths.aliases_path.write_text(
        "entities:\n"
        "  Project Alpha:\n"
        "    - alpha\n"
        "    - proj-alpha\n",
        encoding="utf-8",
    )

    claims = [
        # Project Alpha (explicitly in aliases.yaml -> gets dedicated projects/project-alpha.md)
        _make_claim(
            "clm_alpha_1",
            subject="alpha",
            subject_kind="project",
            kind="project_fact",
            statement="Project Alpha uses SQLite WAL mode.",
            entities=["proj-alpha", "SQLite"],
        ),
        # Temporal shift: newer claim explicitly replaces older claim
        _make_claim(
            "clm_old_runner",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Use pip for Python packaging.",
            valid_from="2024-01-01",
            replaces_previous=False,
        ),
        _make_claim(
            "clm_new_runner",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Use uv instead of pip for Python packaging.",
            valid_from="2026-01-01",
            replaces_previous=True,
        ),
        # Ambiguous undated conflict (same subject/kind, opposing signals)
        _make_claim(
            "clm_conf_a",
            subject="Formatting",
            subject_kind="preferences",
            kind="rule",
            statement="Always use verbose responses.",
            confidence=0.9,
            valid_from=None,
        ),
        _make_claim(
            "clm_conf_b",
            subject="Formatting",
            subject_kind="preferences",
            kind="rule",
            statement="Never use verbose responses; prefer concise replies.",
            confidence=0.8,
            valid_from=None,
        ),
        # Rejected by human in resolutions.yaml
        _make_claim(
            "clm_rejected",
            subject="Preferences",
            subject_kind="preferences",
            kind="rule",
            statement="Ignore tests on Fridays.",
        ),
        # Low-confidence (below 0.65) -> goes to low-confidence.md
        _make_claim(
            "clm_low",
            subject="Random",
            subject_kind="topic",
            kind="topic_note",
            statement="Maybe tried Rust once.",
            confidence=0.35,
        ),
        # Low-confidence BUT promoted by human in resolutions.yaml
        _make_claim(
            "clm_promoted",
            subject="Small Topic",
            subject_kind="topic",
            kind="topic_note",
            statement="Keep notes in plain Markdown.",
            entities=["Plain Markdown", "plain-markdown"],
            confidence=0.40,
        ),
    ]
    _write_claims(paths.claims_path, claims)

    # First run with rejected + promoted in resolutions.yaml (conflict NOT yet resolved)
    paths.resolutions_path.write_text(
        "conflicts: {}\n"
        "rejected_claims:\n"
        "  - id: clm_rejected\n"
        "    reason: Joke\n"
        "promoted_claims:\n"
        "  - id: clm_promoted\n",
        encoding="utf-8",
    )

    def _synth_responder(req: dict[str, Any]) -> dict[str, Any]:
        # Echo bullet lines from user prompt cleanly
        prompt = str(req["messages"][-1]["content"])
        bullets = [ln for ln in prompt.splitlines() if ln.strip().startswith("- ")]
        body = "\n".join(bullets) if bullets else "- Synthesized summary"
        return {"choices": [{"finish_reason": "stop", "message": {"content": body}}]}

    mock_openai_server.chat_responder = _synth_responder

    summary1 = run_synthesize(
        vault, allow_dirty=True, use_llm=True, base_url=mock_openai_server.base_url
    )
    assert summary1.claims_total == len(claims)
    assert summary1.unresolved_conflicts == 1

    # Dedicated project file created via aliases.yaml; Small Topic (<3 claims) routed to general.md
    alpha_file = paths.context_dir / "projects" / "project-alpha.md"
    assert alpha_file.is_file()
    assert "[[Project Alpha]]" in alpha_file.read_text(encoding="utf-8")
    assert not (paths.context_dir / "topics" / "small-topic.md").exists()
    general_text = (paths.context_dir / "general.md").read_text(encoding="utf-8")
    assert "Keep notes in plain Markdown." in general_text

    # Rejected claim absent from preferences.md; temporal winner present; conflict tagged
    prefs_text = (paths.context_dir / "preferences.md").read_text(encoding="utf-8")
    assert "Ignore tests on Fridays." not in prefs_text
    assert "Use uv instead of pip" in prefs_text
    assert "<!-- conflict: C-" in prefs_text

    # Review files populated and exhaustive
    conflicts_text = (paths.review_dir / "conflicts.md").read_text(encoding="utf-8")
    assert "clm_conf_a" in conflicts_text and "clm_conf_b" in conflicts_text

    low_text = (paths.review_dir / "low-confidence.md").read_text(encoding="utf-8")
    assert "clm_low" in low_text
    assert "clm_promoted" not in low_text

    alias_sugg = (paths.review_dir / "alias-suggestions.md").read_text(encoding="utf-8")
    assert "Plain Markdown" in alias_sugg or "plain-markdown" in alias_sugg

    disp_text = (paths.review_dir / "disposition.md").read_text(encoding="utf-8")
    for c in claims:
        assert c.id in disp_text
    assert "superseded_by:clm_new_runner" in disp_text
    assert "rejected_by_human" in disp_text
    assert "low_confidence" in disp_text

    # Now resolve the conflict in resolutions.yaml and re-run -> 0 unresolved conflicts!
    conflict_id_line = [ln for ln in conflicts_text.splitlines() if ln.startswith("## C-")][0]
    conflict_id = conflict_id_line.replace("## ", "").strip()
    paths.resolutions_path.write_text(
        f"conflicts:\n"
        f"  {conflict_id}:\n"
        f"    status: resolved\n"
        f"    winner_claim_ids: [clm_conf_b]\n"
        f"    note: Concise wins\n"
        f"rejected_claims:\n"
        f"  - id: clm_rejected\n"
        f"promoted_claims:\n"
        f"  - id: clm_promoted\n",
        encoding="utf-8",
    )

    summary2 = run_synthesize(vault, allow_dirty=True, use_llm=False)
    assert summary2.unresolved_conflicts == 0
    prefs_text2 = (paths.context_dir / "preferences.md").read_text(encoding="utf-8")
    assert "Never use verbose responses; prefer concise replies." in prefs_text2
    assert "<!-- conflict:" not in prefs_text2
    assert "No unresolved conflicts" in (paths.review_dir / "conflicts.md").read_text(
        encoding="utf-8"
    )
