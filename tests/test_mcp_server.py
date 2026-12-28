"""Tests for zero-leak privacy firewall, reversible alias map, and MCP stdio server."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from yourcontext.mcp_server import (
    McpServerContext,
    generate_client_config,
    handle_jsonrpc_message,
    serve_mcp_stdio,
)
from yourcontext.privacy_firewall import (
    ALIAS_MAP_FILENAME,
    MCP_AUDIT_FILENAME,
    AliasMap,
    PrivacyFirewall,
    hash_query,
)
from yourcontext.vault import init_vault


def _seed_test_vault(tmp_path: Path) -> Path:
    """Create a synthetic vault with PII, paths, secrets, and aliased terms."""
    vault_dir = tmp_path / "vault"
    paths = init_vault(vault_dir, use_git=False)

    alias_map = AliasMap()
    alias_map.add_alias("Acme Corp", category="ORG")
    alias_map.add_alias("Jane Doe", category="PERSON")
    alias_map.add_alias("ProjectX", category="PROJECT")
    alias_map.save(vault_dir)

    archive_doc = paths.archive_dir / "chatgpt-chats" / "projectx-architecture.md"
    archive_doc.write_text(
        "---\n"
        "id: conv-projectx-001\n"
        "source: chatgpt\n"
        "title: ProjectX Rust Async Architecture with Jane Doe\n"
        "created_at: 2026-02-14T10:20:00Z\n"
        "updated_at: 2026-02-15T12:00:00Z\n"
        "signal_tier: A\n"
        "---\n\n"
        "#### Human (2026-02-14T10:20:00Z)\n"
        "Jane Doe at Acme Corp reviewed ProjectX async pipeline.\n"
        "Contact jane.doe@acmecorp.example or see C:\\Users\\alice\\Documents\\secret-plan.txt.\n"
        "Also check /home/alice/secrets/keys.env and 10_archive/chatgpt-chats/secret-chat.md.\n"
        "Auth header: Bearer supersecrettokenvalue1234567890.\n"
        "Key: sk-ant-api03-abcdef1234567890abcdef.\n"
        "Link: https://internal.example.com/report?api_key=secret123&user=jane\n\n"
        "#### Assistant (2026-02-14T10:21:00Z)\n"
        "ProjectX should use structured concurrency and bounded channels.\n",
        encoding="utf-8",
    )

    profile_file = paths.context_dir / "profile.md"
    profile_file.write_text(
        "# Owner Profile\n\n"
        "Systems engineer collaborating with Jane Doe at Acme Corp on ProjectX.\n"
        "Primary email: jane.doe@acmecorp.example\n"
        "Local repo: C:\\Users\\alice\\Documents\\secret-plan.txt\n"
        "Token: Bearer supersecrettokenvalue1234567890\n",
        encoding="utf-8",
    )

    topic_file = paths.context_dir / "topics" / "rust-async.md"
    topic_file.write_text(
        "# Rust Async Notes\n\n"
        "ProjectX uses Tokio for async IO. Jane Doe at Acme Corp approved the design.\n"
        "Reference: https://internal.example.com/report?api_key=secret123&user=jane\n",
        encoding="utf-8",
    )

    secret_topic_file = paths.context_dir / "projects" / "ProjectX.md"
    secret_topic_file.write_text(
        "# ProjectX Overview\n\nConfidential roadmap for Acme Corp.\n",
        encoding="utf-8",
    )

    paths.claims_path.write_text(
        json.dumps(
            {
                "id": "claim-001",
                "text": "ProjectX adopts bounded async channels for Acme Corp.",
                "confidence": 0.92,
                "category": "architecture",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    return vault_dir


# ---------------------------------------------------------------------------
# AliasMap tests
# ---------------------------------------------------------------------------


def test_alias_map_round_trip_longest_match_and_persistence(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir, use_git=False)

    amap = AliasMap()
    p_short = amap.add_alias("Acme Corp", category="ORG")
    p_long = amap.add_alias("Acme Corp Labs", category="ORG")
    p_person = amap.add_alias("Jane Doe", category="PERSON")
    p_dup = amap.add_alias("acme corp", category="ORG")

    assert p_short == "[ORG-001]"
    assert p_long == "[ORG-002]"
    assert p_person == "[PERSON-001]"
    assert p_dup == p_short

    text = "ACME CORP LABS partnered with acme corp and Jane Doe (not Janet)."
    pseudo_text, hits = amap.pseudonymize(text)
    assert hits == 3
    assert "[ORG-002]" in pseudo_text
    assert "[ORG-001]" in pseudo_text
    assert "[PERSON-001]" in pseudo_text
    assert "Janet" in pseudo_text
    assert "Acme" not in pseudo_text
    assert "Jane Doe" not in pseudo_text

    restored = amap.rehydrate(pseudo_text)
    assert "Acme Corp Labs" in restored
    assert "Acme Corp" in restored
    assert "Jane Doe" in restored
    assert "[ORG-001]" not in restored
    assert "[ORG-002]" not in restored

    saved_path = amap.save(vault_dir)
    assert saved_path.name == ALIAS_MAP_FILENAME
    assert saved_path.is_file()

    reloaded = AliasMap.load(vault_dir)
    assert reloaded.entries == amap.entries
    reloaded_pseudo, reloaded_hits = reloaded.pseudonymize("Acme Corp Labs + Jane Doe")
    assert reloaded_hits == 2
    assert reloaded_pseudo == "[ORG-002] + [PERSON-001]"


def test_alias_map_rejects_empty_term() -> None:
    amap = AliasMap()
    with pytest.raises(ValueError):
        amap.add_alias("   ")


# ---------------------------------------------------------------------------
# PrivacyFirewall tests
# ---------------------------------------------------------------------------


def test_privacy_firewall_scrubs_all_sensitive_categories() -> None:
    amap = AliasMap()
    amap.add_alias("Acme Corp", category="ORG")
    amap.add_alias("Jane Doe", category="PERSON")
    amap.add_alias("ProjectX", category="PROJECT")

    fw = PrivacyFirewall(alias_map=amap)
    raw = (
        "Jane Doe at Acme Corp leads ProjectX.\n"
        "Email: jane.doe@acmecorp.example\n"
        "Win: C:\\Users\\alice\\Documents\\secret-plan.txt\n"
        "Posix: /home/alice/secrets/keys.env\n"
        "Bearer: Bearer supersecrettokenvalue1234567890\n"
        "API: sk-ant-api03-abcdef1234567890abcdef\n"
        "URL: https://internal.example.com/report?api_key=secret123&user=jane\n"
    )

    result = fw.scrub(raw, max_bytes=4096)
    scrubbed, bytes_out, counts, alias_hits = result

    assert bytes_out == len(scrubbed.encode("utf-8"))
    assert bytes_out <= 4096
    assert alias_hits == 3
    assert counts["emails"] >= 1
    assert counts["paths"] >= 2
    assert counts["secrets"] >= 2
    assert counts["url_queries"] >= 1

    for forbidden in (
        "Jane Doe",
        "Acme Corp",
        "ProjectX",
        "jane.doe@acmecorp.example",
        "C:\\Users\\alice",
        "/home/alice/secrets",
        "supersecrettokenvalue1234567890",
        "sk-ant-api03-abcdef1234567890abcdef",
        "api_key=secret123",
    ):
        assert forbidden not in scrubbed

    assert "[PERSON-001]" in scrubbed
    assert "[ORG-001]" in scrubbed
    assert "[PROJECT-001]" in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_PATH]" in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed
    assert "[REDACTED_QUERY]" in scrubbed


def test_privacy_firewall_enforces_strict_utf8_max_bytes() -> None:
    fw = PrivacyFirewall()
    text = "\n".join(f"Line {i:03d}: résumé café data payload" for i in range(50))
    res = fw.scrub(text, max_bytes=200)

    assert res.bytes_out <= 200
    assert len(res.scrubbed_text.encode("utf-8")) == res.bytes_out
    assert "Line 000:" in res.scrubbed_text

    # Single huge multibyte line must also respect max_bytes strictly.
    huge_line = "é" * 500
    res_small = fw.scrub(huge_line, max_bytes=50)
    assert res_small.bytes_out <= 50
    assert len(res_small.scrubbed_text.encode("utf-8")) == res_small.bytes_out


# ---------------------------------------------------------------------------
# MCP Protocol & Zero-Leak tests
# ---------------------------------------------------------------------------


def test_mcp_protocol_lifecycle_and_errors(tmp_path: Path) -> None:
    vault_dir = _seed_test_vault(tmp_path)
    ctx = McpServerContext.from_vault(vault_dir)

    init_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        ctx,
    )
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == "2024-11-05"
    assert init_resp["result"]["serverInfo"] == {
        "name": "yourcontext-firewall",
        "version": "0.2.0",
    }
    assert init_resp["result"]["capabilities"] == {"tools": {}}

    notif_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ctx,
    )
    assert notif_resp is None

    ping_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}, ctx)
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, ctx)
    assert list_resp is not None
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert tool_names == [
        "search_work",
        "fetch_work",
        "search_facet",
        "fetch_facet",
        "search_context",
        "get_profile",
        "get_topic_brief",
        "list_context_topics",
        "route_topics",
    ]

    unknown_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        ctx,
    )
    assert unknown_resp is not None
    assert unknown_resp["error"]["code"] == -32601

    bad_tool_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "nonexistent_tool", "arguments": {}},
        },
        ctx,
    )
    assert bad_tool_resp is not None
    assert bad_tool_resp["error"]["code"] == -32602

    bad_args_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "search_context", "arguments": {"query": "", "max_results": 99}},
        },
        ctx,
    )
    assert bad_args_resp is not None
    assert bad_args_resp["error"]["code"] == -32602

    bad_tiers_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "search_context",
                "arguments": {"query": "async", "tiers": ["Z"]},
            },
        },
        ctx,
    )
    assert bad_tiers_resp is not None
    assert bad_tiers_resp["error"]["code"] == -32602


def test_mcp_all_four_tools_zero_leak_and_audit_log(tmp_path: Path) -> None:
    vault_dir = _seed_test_vault(tmp_path)
    ctx = McpServerContext.from_vault(vault_dir)

    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_context", {"query": "async concurrency", "max_results": 5, "tiers": ["A", "B"]}),
        ("get_profile", {"max_bytes": 4096}),
        ("get_topic_brief", {"topic": "rust-async", "max_bytes": 4096}),
        ("list_context_topics", {}),
    ]

    forbidden_substrings = (
        "Jane Doe",
        "Acme Corp",
        "ProjectX",
        "jane.doe@acmecorp.example",
        "C:\\Users\\alice",
        "/home/alice/secrets",
        "10_archive/chatgpt-chats",
        "supersecrettokenvalue1234567890",
        "sk-ant-api03-abcdef1234567890abcdef",
        "api_key=secret123",
        str(vault_dir),
    )

    outputs: dict[str, str] = {}
    for idx, (tool_name, arguments) in enumerate(calls, start=10):
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            ctx,
        )
        assert resp is not None
        assert "result" in resp, f"Unexpected error for {tool_name}: {resp}"
        assert resp["result"]["isError"] is False
        text = resp["result"]["content"][0]["text"]
        outputs[tool_name] = text

        for secret in forbidden_substrings:
            assert secret not in text, f"Leaked {secret!r} in {tool_name}: {text}"

    assert "[PROJECT-001]" in outputs["search_context"]
    assert "# Personal Profile Summary (Share-Safe)" in outputs["get_profile"]
    assert "[PROJECT-001]" in outputs["get_topic_brief"]
    assert "[PROJECT-001]" in outputs["list_context_topics"]
    assert "Claims: 1" in outputs["list_context_topics"]

    audit_path = vault_dir / ".yourcontext" / MCP_AUDIT_FILENAME
    assert audit_path.is_file()
    audit_raw = audit_path.read_text(encoding="utf-8")
    audit_lines = [line for line in audit_raw.splitlines() if line.strip()]
    assert len(audit_lines) == 4

    # Verify audit log contains zero raw query text or PII.
    assert "async concurrency" not in audit_raw
    assert "rust-async" not in audit_raw
    for secret in forbidden_substrings:
        assert secret not in audit_raw

    parsed_records = [json.loads(line) for line in audit_lines]
    assert [r["tool"] for r in parsed_records] == [
        "search_context",
        "get_profile",
        "get_topic_brief",
        "list_context_topics",
    ]
    assert parsed_records[0]["query_hash"] == hash_query("async concurrency")
    assert all(isinstance(r["bytes_out"], int) and r["bytes_out"] > 0 for r in parsed_records)
    assert all(isinstance(r["redactions"], dict) for r in parsed_records)
    assert all(isinstance(r["alias_hits"], int) for r in parsed_records)


def test_serve_mcp_stdio_and_client_config(tmp_path: Path) -> None:
    vault_dir = _seed_test_vault(tmp_path)

    requests = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "{not valid json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]
    ) + "\n"

    in_buf = io.StringIO(requests)
    out_buf = io.StringIO()
    err_buf = io.StringIO()

    serve_mcp_stdio(
        vault_dir,
        max_bytes=8000,
        read_only_audit=True,
        stdin=in_buf,
        stdout=out_buf,
        stderr=err_buf,
    )

    out_lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(out_lines) == 3
    assert out_lines[0]["id"] == 1
    assert out_lines[0]["result"]["protocolVersion"] == "2024-11-05"
    assert out_lines[1]["error"]["code"] == -32700
    assert out_lines[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert "ready" in err_buf.getvalue().lower()
    assert not (vault_dir / ".yourcontext" / MCP_AUDIT_FILENAME).exists()

    cfg = generate_client_config(vault_dir)
    assert "mcpServers" in cfg
    server_cfg = cfg["mcpServers"]["yourcontext"]
    assert server_cfg["command"] == "yourcontext"
    assert str(vault_dir.resolve()) in server_cfg["args"]


def test_firewall_alias_inside_url_or_email_never_leaks_secrets() -> None:
    am = AliasMap({"AcmeCorp": "[ORG-001]"})
    fw = PrivacyFirewall(alias_map=am)
    text = (
        "URL1: https://api.example.com/v1?org=AcmeCorp&api_key=secret123\n"
        "URL2: https://acmecorp.com/v1?api_key=secret123\n"
        "Email: alice@acmecorp.com\n"
        "Prose: AcmeCorp built the platform.\n"
    )
    res = fw.scrub(text, max_bytes=4096)
    assert "secret123" not in res.scrubbed_text
    assert "api_key" not in res.scrubbed_text
    assert "alice@" not in res.scrubbed_text
    assert "AcmeCorp" not in res.scrubbed_text
    assert "[REDACTED_EMAIL]" in res.scrubbed_text
    assert "[REDACTED_QUERY]" in res.scrubbed_text
    assert "[ORG-001] built the platform." in res.scrubbed_text
