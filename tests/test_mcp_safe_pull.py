"""Frozen Red-first tests for MCP split-permission SafePull tools and work-only profile."""

from __future__ import annotations

from pathlib import Path

from yourcontext.mcp_server import McpServerContext, handle_jsonrpc_message
from yourcontext.privacy_firewall import AliasMap
from yourcontext.profile import ProfileOptions, build_profile
from yourcontext.vault import init_vault


def _build_mcp_vault(vault: Path) -> Path:
    init_vault(vault, use_git=False)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (chat_dir / "work-001.md").write_text(
        """---
id: doc-work-1
logical_id: work-001
source_type: anthropic_chat
created_at: 2026-11-10T10:00:00Z
updated_at: 2026-11-10T11:00:00Z
title: PrivateTitleCodename SQLite indexing
signal_tier: A
token_estimate: 120
needs_ocr: false
---
## Human (2026-11-10T10:00:00Z)
We decided to use SQLite FTS5 WAL mode for local indexing architecture.
""",
        encoding="utf-8",
    )
    (chat_dir / "personal-001.md").write_text(
        "---\n"
        "id: doc-pers-1\n"
        "logical_id: personal-001\n"
        "source_type: anthropic_chat\n"
        "created_at: 2026-11-12T10:00:00Z\n"
        "updated_at: 2026-11-12T11:00:00Z\n"
        "title: Personal family diary and launch fears\n"
        "signal_tier: B\n"
        "token_estimate: 140\n"
        "needs_ocr: false\n"
        "---\n"
        "## Human (2026-11-12T10:00:00Z)\n"
        "My goal for Q1 is to ship the local open-source CLI tool cleanly. "
        "I keep spiraling with imposter syndrome and childhood shame when thinking about launch.\n",
        encoding="utf-8",
    )
    (chat_dir / "health-001.md").write_text(
        """---
id: doc-health-1
logical_id: health-001
source_type: anthropic_chat
created_at: 2026-11-14T10:00:00Z
updated_at: 2026-11-14T11:00:00Z
title: Clinic doctor blood pressure appointment
signal_tier: B
token_estimate: 90
needs_ocr: false
---
## Human (2026-11-14T10:00:00Z)
My doctor reviewed my blood pressure prescription dosage at the clinic.
""",
        encoding="utf-8",
    )

    ctx_dir = vault / "20_context" / "topics"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    (ctx_dir / "indie-pricing.md").write_text(
        "---\ntitle: Pricing Strategy\nupdated_at: 2026-11-15T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "We prefer one-time local-first indie pricing for developer tools.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    (ctx_dir / "email-hygiene.md").write_text(
        "---\ntitle: Email Hygiene\nupdated_at: 2026-11-15T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "Archive old email threads weekly using automated engineering scripts.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    (ctx_dir / "private-therapy-log.md").write_text(
        "---\ntitle: Therapy Notes\nupdated_at: 2026-11-15T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "My therapist helped me unpack childhood trauma and panic attacks.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    return vault


def _call_tool(ctx: McpServerContext, name: str, arguments: dict[str, object]) -> str:
    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        ctx,
    )
    assert resp is not None
    assert "result" in resp, resp
    return str(resp["result"]["content"][0]["text"])


def test_mcp_search_work_and_fetch_work_never_leak_titles_or_locked_docs(
    tmp_path: Path,
) -> None:
    vault = _build_mcp_vault(tmp_path / "vault")
    ctx = McpServerContext.from_vault(vault)

    out = _call_tool(ctx, "search_work", {"query": "SQLite FTS5 indexing"})
    assert "UNIT-" in out
    assert "SQLite FTS5" in out
    assert "PrivateTitleCodename" not in out
    assert "blood pressure" not in out.lower()
    assert "imposter syndrome" not in out.lower()

    # Extract first handle and fetch via fetch_work
    handle = next(tok.strip("[]") for tok in out.split() if "UNIT-" in tok)
    fetched = _call_tool(ctx, "fetch_work", {"handles": [handle]})
    assert "SQLite FTS5" in fetched
    assert "PrivateTitleCodename" not in fetched


def test_mcp_search_facet_and_fetch_facet_extract_personal_goal_only(tmp_path: Path) -> None:
    vault = _build_mcp_vault(tmp_path / "vault")
    ctx = McpServerContext.from_vault(vault)

    s_out = _call_tool(
        ctx,
        "search_facet",
        {"compartment": "personal", "query": "Q1 open-source CLI", "epistemic": ["goal"]},
    )
    assert "UNIT-" in s_out
    assert "Q1" in s_out
    assert "imposter syndrome" not in s_out.lower()
    assert "childhood shame" not in s_out.lower()

    handle = next(tok.strip("[]") for tok in s_out.split() if "UNIT-" in tok)
    f_out = _call_tool(
        ctx,
        "fetch_facet",
        {"compartment": "personal", "handles": [handle], "epistemic": ["goal"]},
    )
    assert "Q1" in f_out
    assert "imposter syndrome" not in f_out.lower()


def test_mcp_reloads_alias_map_and_syncs_new_files_live(tmp_path: Path) -> None:
    vault = _build_mcp_vault(tmp_path / "vault")
    ctx = McpServerContext.from_vault(vault)

    # Initial search warms the server context
    _ = _call_tool(ctx, "search_work", {"query": "SQLite"})

    # Now add a brand new archive file AND update alias-map.json WITHOUT restarting server
    aliases = AliasMap()
    aliases.add_alias("HyperionEngine", category="PROJECT")
    aliases.save(vault)

    (vault / "10_archive" / "anthropic-chats" / "fresh-work.md").write_text(
        """---
id: doc-fresh-1
logical_id: fresh-work
source_type: anthropic_chat
created_at: 2026-11-20T10:00:00Z
updated_at: 2026-11-20T11:00:00Z
title: Fresh note
signal_tier: A
token_estimate: 80
needs_ocr: false
---
## Human (2026-11-20T10:00:00Z)
We decided to build HyperionEngine with Rust async architecture and zero dependencies.
""",
        encoding="utf-8",
    )

    out = _call_tool(ctx, "search_work", {"query": "Rust async architecture"})
    assert "[PROJECT-001]" in out
    assert "HyperionEngine" not in out


def test_mcp_get_topic_brief_multiword_and_no_substring_false_positives(tmp_path: Path) -> None:
    vault = _build_mcp_vault(tmp_path / "vault")
    ctx = McpServerContext.from_vault(vault)

    # Multi-word topic matches stripped 20_context note
    brief = _call_tool(ctx, "get_topic_brief", {"topic": "indie pricing"})
    assert "one-time local-first indie pricing" in brief.lower()
    assert "yourcontext:begin" not in brief
    assert "indie-pricing" not in brief

    # "ai" must NOT match "email"
    brief_ai = _call_tool(ctx, "get_topic_brief", {"topic": "ai"})
    assert "email threads" not in brief_ai.lower()


def test_mcp_list_context_topics_hides_sensitive_stems_and_get_profile_work_only(
    tmp_path: Path,
) -> None:
    vault = _build_mcp_vault(tmp_path / "vault")
    ctx = McpServerContext.from_vault(vault)

    topics = _call_tool(ctx, "list_context_topics", {})
    assert "indie-pricing" in topics
    assert "private-therapy-log" not in topics
    assert "therapy" not in topics.lower()

    # ProfileOptions(work_only=True) filters out health/psych notes inside profile.py
    prof = build_profile(vault, options=ProfileOptions(work_only=True), write_outputs=False)
    assert "blood pressure" not in prof.share_safe_markdown.lower()
    assert "imposter syndrome" not in prof.share_safe_markdown.lower()

    mcp_prof = _call_tool(ctx, "get_profile", {})
    assert "blood pressure" not in mcp_prof.lower()
    assert "imposter syndrome" not in mcp_prof.lower()
    assert len(mcp_prof.encode("utf-8")) <= 5000
