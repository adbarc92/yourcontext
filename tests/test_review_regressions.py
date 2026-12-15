"""Regression tests pinning every Critical and Important finding from Milestone 2 code review."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app
from yourcontext.config import PipelineConfig, VaultConfig, save_config
from yourcontext.db import ArchiveDocRow, ManifestDB
from yourcontext.export import run_export
from yourcontext.extract import run_extract
from yourcontext.ingest import run_ingest
from yourcontext.llm import extract_json_payload
from yourcontext.models import (
    ArchiveFrontmatter,
    Claim,
    ContextFrontmatter,
    estimate_tokens_text,
    parse_frontmatter_doc,
    render_frontmatter_doc,
)
from yourcontext.synthesize import run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault

runner = CliRunner()


def _claim(
    cid: str,
    *,
    subject: str,
    subject_kind: str,
    kind: str,
    statement: str,
    entities: list[str] | None = None,
    valid_from: str | None = "2026-01-10",
    replaces_previous: bool = False,
) -> Claim:
    return Claim(
        id=cid,
        doc_id="doc_r1",
        chunk_idx=0,
        source_archive="10_archive/claude-code/doc_r1.md",
        subject=subject,
        subject_kind=subject_kind,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        statement=statement,
        entities=entities or [],
        confidence=0.9,
        valid_from=valid_from,
        replaces_previous=replaces_previous,
        evidence_quote=statement,
        extracted_at="2026-12-13T00:00:00Z",
        model_id="qwen3-14b",
        prompt_version="ext_test",
    )


def test_synthesize_no_false_conflicts_or_unrelated_temporal_wipeout(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    claims = [
        # Unrelated positive and negative rules under same (Preferences, rule) -> MUST NOT conflict
        _claim(
            "clm_r_uv",
            subject="Preferences",
            subject_kind="preferences",
            kind="rule",
            statement="Use uv for Python virtual environments.",
            entities=["uv", "Python"],
        ),
        _claim(
            "clm_r_git",
            subject="Preferences",
            subject_kind="preferences",
            kind="rule",
            statement="Never push directly to main branch.",
            entities=["git"],
        ),
        # Temporal replacement on pip->uv MUST NOT wipe out unrelated 2024 dark-mode preference
        _claim(
            "clm_p_dark",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Prefer dark mode in all editors.",
            valid_from="2024-01-01",
        ),
        _claim(
            "clm_p_pip",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Use pip for Python packages.",
            entities=["pip"],
            valid_from="2024-02-01",
        ),
        _claim(
            "clm_p_uv",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Switched from pip to uv for Python packages.",
            entities=["pip", "uv"],
            valid_from="2026-01-01",
            replaces_previous=True,
        ),
        # Invalid valid_from='null' with replaces_previous=True MUST NOT supersede dated claims
        _claim(
            "clm_p_bad_date",
            subject="Preferences",
            subject_kind="preferences",
            kind="preference",
            statement="Use C++ and .NET for native tooling.",
            entities=["C++", ".NET"],
            valid_from="null",
            replaces_previous=True,
        ),
    ]
    paths.claims_path.write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\n", encoding="utf-8"
    )

    summary = run_synthesize(vault, allow_dirty=True, use_llm=False)
    assert summary.unresolved_conflicts == 0
    assert summary.claims_superseded == 1  # ONLY clm_p_pip superseded by clm_p_uv!

    prefs = (paths.context_dir / "preferences.md").read_text(encoding="utf-8")
    assert "Use [[uv]] for [[Python]] virtual environments." in prefs
    assert "Never push directly to main branch." in prefs
    assert "Prefer dark mode in all editors." in prefs
    assert "Switched from [[pip]] to [[uv]]" in prefs
    assert "[[C++]]" in prefs and "[[.NET]]" in prefs

    disp = (paths.review_dir / "disposition.md").read_text(encoding="utf-8")
    assert "superseded_by:clm_p_uv" in disp
    assert "clm_p_dark" in disp and "included:20_context/preferences.md" in disp


def test_synthesize_human_owned_disposition_empty_targets_and_stale_clearing(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    # Human-owned profile.md (managed_by: human) -> must NOT report claims as included
    human_profile = paths.context_dir / "profile.md"
    human_profile.write_text(
        "---\n"
        "id: ctx_profile\n"
        "kind: profile\n"
        "managed_by: human\n"
        "priority: 1\n"
        "export_targets: []\n"
        "summary: Human profile\n"
        "updated_at: '2026-01-01T00:00:00Z'\n"
        "source_claim_count: 0\n"
        "---\n\n# Profile\nHand-owned.\n",
        encoding="utf-8",
    )

    # Mixed preferences.md with explicit empty export_targets: []
    pref_file = paths.context_dir / "preferences.md"
    pref_file.write_text(
        "---\n"
        "id: ctx_preferences\n"
        "kind: preferences\n"
        "managed_by: mixed\n"
        "priority: 1\n"
        "export_targets: []\n"
        "summary: Opted out\n"
        "updated_at: '2026-01-01T00:00:00Z'\n"
        "source_claim_count: 1\n"
        "---\n\n"
        "<!-- yourcontext:begin -->\nOld rejected claim.\n<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )

    claims = [
        _claim(
            "clm_prof",
            subject="Profile",
            subject_kind="profile",
            kind="profile",
            statement="Lives in Colorado.",
        ),
        _claim(
            "clm_pref_rej",
            subject="Preferences",
            subject_kind="preferences",
            kind="rule",
            statement="Old rejected claim.",
        ),
    ]
    paths.claims_path.write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\n", encoding="utf-8"
    )
    paths.resolutions_path.write_text(
        "conflicts: {}\nrejected_claims:\n  - id: clm_pref_rej\npromoted_claims: []\n",
        encoding="utf-8",
    )

    summary = run_synthesize(vault, allow_dirty=True, use_llm=False)
    assert summary.claims_included == 0
    disp = (paths.review_dir / "disposition.md").read_text(encoding="utf-8")
    assert "skipped_human_owned:20_context/profile.md" in disp

    # Stale rejected claim in preferences.md cleared AND export_targets: [] preserved!
    meta, body = parse_frontmatter_doc(pref_file.read_text(encoding="utf-8"))
    assert meta["export_targets"] == []
    assert meta["source_claim_count"] == 0
    assert "Old rejected claim." not in body
    assert "_No active claims._" in body


def test_export_strict_budget_and_inline_survival_with_80_files(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    save_config(
        VaultConfig(pipeline=PipelineConfig(export_claude_budget_bytes=2048)),
        paths.config_path,
    )

    def _put(rel: str, prio: int, summary: str, body: str) -> None:
        fm = ContextFrontmatter(
            id=f"id_{rel}",
            kind="topic",
            managed_by="mixed",
            priority=prio,
            export_targets=["claude"],
            summary=summary,
            updated_at="2026-12-13T00:00:00Z",
            source_claim_count=1,
        )
        out = paths.context_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_frontmatter_doc(fm.model_dump(mode="python"), body), encoding="utf-8")

    _put("manual/rules.md", 1, "Core rules", "# Core Rules\n\nPriority 1 MUST appear inline.\n")
    for idx in range(80):
        _put(
            f"topics/topic-{idx:03d}.md",
            3,
            f"Summary for topic number {idx:03d} with extra descriptive text",
            f"# Topic {idx:03d}\n\n" + ("Detail line.\n" * 15),
        )

    res = run_export(vault, fmt="claude")[0]
    assert res.bytes_written <= 2048
    assert res.included_count >= 1
    text = res.output_path.read_text(encoding="utf-8")
    assert "Priority 1 MUST appear inline." in text
    assert "## Additional Context Index" in text
    assert "more files in `20_context/`" in text


def test_extract_limit_advances_force_prunes_stale_and_json_fences_in_values(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    # 1. JSON string value containing fenced code block must parse cleanly
    raw_with_fence = json.dumps(
        {"claims": [{"evidence_quote": "```python\nprint(1)\n```"}]}
    )
    parsed = extract_json_payload(raw_with_fence)
    assert parsed["claims"][0]["evidence_quote"].startswith("```python")

    # 2. --limit advances across uncheckpointed docs & --force prunes old claims
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    db = ManifestDB(paths.manifest_db_path)
    try:
        for did in ("doc_1", "doc_2"):
            body = f"# {did}\nDurable fact about {did}.\n"
            fm = ArchiveFrontmatter(
                id=did,
                source_type="claude_code_rules",
                source_hash=f"sha256:{did}",
                source_relpath=f"{did}.md",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
                title=did,
                signal_tier="A",
                token_estimate=estimate_tokens_text(body),
            )
            p = paths.archive_dir / "claude-code" / f"{did}.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            rendered = render_frontmatter_doc(fm.model_dump(mode="python"), body)
            p.write_text(rendered, encoding="utf-8")
            db.upsert_archive_doc(
                ArchiveDocRow(
                    doc_id=did,
                    logical_id=None,
                    source_type="claude_code_rules",
                    archive_relpath=f"claude-code/{did}.md",
                    source_hash=f"sha256:{did}",
                    source_relpath=f"{did}.md",
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-01T00:00:00Z",
                    title=did,
                    signal_tier="A",
                    token_estimate=10,
                    needs_ocr=False,
                    asset_ref=None,
                    message_count=1,
                    size_bytes=len(body),
                    ingested_at="2026-12-13T00:00:00Z",
                )
            )
    finally:
        db.close()

    call_n = {"n": 0}

    def _responder(req: dict[str, Any]) -> dict[str, Any]:
        call_n["n"] += 1
        user_text = str(req["messages"][-1]["content"])
        tag = "doc_1" if "doc_1" in user_text else "doc_2"
        payload = {
            "claims": [
                {
                    "subject": tag,
                    "subject_kind": "project",
                    "kind": "project_fact",
                    "statement": f"Statement v{call_n['n']} for {tag}",
                    "entities": [tag],
                    "confidence": 0.9,
                    "valid_from": "null",  # invalid placeholder -> should fall back to 2026-01-01
                    "evidence_quote": "```python\nprint(1)\n```",
                }
            ]
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    mock_openai_server.chat_responder = _responder

    s1 = run_extract(vault, tiers=("A",), limit=1, base_url=mock_openai_server.base_url)
    assert s1.chunks_processed == 1
    # Second --limit 1 call MUST advance to doc_2 instead of re-selecting completed doc_1!
    s2 = run_extract(vault, tiers=("A",), limit=1, base_url=mock_openai_server.base_url)
    assert s2.chunks_processed == 1

    all_claims = [
        Claim.model_validate_json(ln)
        for ln in paths.claims_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert {c.doc_id for c in all_claims} == {"doc_1", "doc_2"}
    assert all(c.valid_from == "2026-01-01" for c in all_claims)

    # --force on limit=1 replaces doc_1's old claim without leaving duplicates
    run_extract(vault, tiers=("A",), limit=1, force=True, base_url=mock_openai_server.base_url)
    after_force = [
        Claim.model_validate_json(ln)
        for ln in paths.claims_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    doc1_claims = [c for c in after_force if c.doc_id == "doc_1"]
    assert len(doc1_claims) == 1
    assert "v3" in doc1_claims[0].statement


def test_ingest_bom_backslash_zip_huge_jsonl_line_doc_binary_and_cli_validation(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    # 1. Windows backslash zip member + UTF-8 BOM conversations.json + extra unknown .json
    bom_convs = b"\xef\xbb\xbf" + json.dumps(
        [
            {
                "uuid": "bom-chat-1",
                "name": "BOM Chat",
                "created_at": "2026-01-01T00:00:00Z",
                "chat_messages": [{"sender": "human", "text": "BOM chat text works."}],
            }
        ]
    ).encode("utf-8")
    with zipfile.ZipFile(src / "win_export.zip", "w") as zf:
        zf.writestr("nested\\conversations.json", bom_convs)
        zf.writestr("nested\\extra_meta.json", json.dumps({"custom": "preserved"}))

    # 2. Content-sniffed .jsonl outside .claude/ whose first line is > 64 KB
    huge_first_line = json.dumps(
        {"type": "file-history-snapshot", "sessionId": "huge-sess-1", "blob": "A" * 70_000}
    )
    second_line = json.dumps(
        {
            "type": "user",
            "sessionId": "huge-sess-1",
            "message": {"role": "user", "content": "Huge first line sniff works."},
        }
    )
    (src / "renamed_session.jsonl").write_text(
        f"{huge_first_line}\n{second_line}\n", encoding="utf-8"
    )

    # 3. Legacy binary .doc -> must set needs_ocr=True and tier C (no binary garbage)
    (src / "legacy.doc").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1binary-ole-doc")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False, raw_mode="copy")
    run_triage([src], vault)
    summary = run_ingest(vault)
    assert summary.errors == 0

    chat_files = list((paths.archive_dir / "anthropic-chats").glob("*.md"))
    assert len(chat_files) == 1
    assert "BOM chat text works." in chat_files[0].read_text(encoding="utf-8")

    # Extra .json preserved in artifacts/ instead of silently dropped
    art_files = list((paths.archive_dir / "artifacts").glob("*.md"))
    assert any("preserved" in f.read_text(encoding="utf-8") for f in art_files)

    # Huge first-line .jsonl sniffed as claude_code_session!
    cc_files = list((paths.archive_dir / "claude-code").glob("*.md"))
    assert any("Huge first line sniff works." in f.read_text(encoding="utf-8") for f in cc_files)

    # Legacy .doc marked needs_ocr=True -> Tier C
    run_tier(vault)
    doc_files = list((paths.archive_dir / "documents").glob("*.md"))
    assert len(doc_files) == 1
    meta, _ = parse_frontmatter_doc(doc_files[0].read_text(encoding="utf-8"))
    assert meta["needs_ocr"] is True
    assert meta["signal_tier"] == "C"

    # CLI validation checks: bad --run-id and bad --tiers
    with pytest.raises(ValueError):
        run_ingest(vault, run_id="run_does_not_exist")

    res_bad_tier = runner.invoke(app, ["extract", "--vault", str(vault), "--tiers", "A,Z"])
    assert res_bad_tier.exit_code == 1
    assert "invalid" in res_bad_tier.output.lower()
