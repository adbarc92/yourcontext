"""Integration tests for v2 CLI commands and Local UI Memory Workspace routes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.privacy_firewall import AliasMap, PrivacyFirewall, hash_query
from yourcontext.ui import LocalUiServer
from yourcontext.vault import init_vault

runner = CliRunner()


def _seed_v2_vault(tmp_path: Path) -> Path:
    """Create a synthetic vault with multi-month docs, claims, aliases, and PII."""
    vault = tmp_path / "v2_vault"
    paths = init_vault(vault, use_git=False)

    alias_map = AliasMap()
    alias_map.add_alias("Acme Corp", category="ORG")
    alias_map.add_alias("Jane Doe", category="PERSON")
    alias_map.save(vault)

    archive_dir = paths.archive_dir / "anthropic-chats"
    archive_dir.mkdir(parents=True, exist_ok=True)

    months = ["2025-11", "2025-12", "2026-01", "2026-02"]
    for idx, ym in enumerate(months):
        meta: dict[str, Any] = {
            "id": f"doc_rust_{idx:02d}",
            "logical_id": f"rust_async:{idx:02d}",
            "source_type": "anthropic_memory" if idx == 0 else "anthropic_chat",
            "title": f"Rust Async Architecture Tradeoffs ({idx})",
            "created_at": f"{ym}-10T10:00:00Z",
            "updated_at": f"{ym}-12T10:00:00Z",
            "signal_tier": "A" if idx < 2 else "B",
        }
        body = (
            f"# Rust Async Architecture Tradeoffs ({idx})\n\n"
            f"## Human ({ym}-10T10:00:00Z)\n\n"
            f"Jane Doe at Acme Corp asked about Rust Async Architecture invariants, "
            f"latency benchmarks, and distributed concurrency design.\n"
            f"Contact jane.doe@acmecorp.example or inspect "
            f"C:\\Users\\alice\\Documents\\secret-plan.txt and "
            f"/home/alice/secrets/keys.env.\n"
            f"Auth: Bearer supersecrettokenvalue1234567890.\n\n"
            f"## Assistant ({ym}-10T10:05:00Z)\n\n"
            f"Use bounded channels, deterministic telemetry, and explicit backpressure "
            f"for Rust Async Architecture.\n"
        )
        (archive_dir / f"doc_rust_{idx:02d}.md").write_text(
            render_frontmatter_doc(meta, body), encoding="utf-8"
        )

    claims = [
        Claim(
            id=f"clm_v2_{i:04d}",
            doc_id=f"doc_rust_{i:02d}",
            chunk_idx=0,
            source_archive=f"10_archive/anthropic-chats/doc_rust_{i:02d}.md",
            subject="Rust Async Architecture",
            subject_kind="topic",
            kind="decision",
            statement=(
                "Always bound channel capacity and measure tail latency in Rust Async Architecture."
            ),
            entities=["Rust", "Tokio"],
            confidence=0.92,
            valid_from=f"{months[i]}-12",
            replaces_previous=False,
            evidence_quote="Use bounded channels and explicit backpressure.",
            extracted_at=f"{months[i]}-12T12:00:00Z",
            model_id="synth-model",
            prompt_version="ext_v2_test",
        )
        for i in range(len(months))
    ]
    paths.claims_path.write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\n", encoding="utf-8"
    )
    return vault


def test_cli_index_profile_mcp_and_alias(tmp_path: Path) -> None:
    vault = _seed_v2_vault(tmp_path)

    # 1. `yourcontext index`
    res_idx = runner.invoke(app, ["index", "--vault", str(vault)])
    assert res_idx.exit_code == 0, res_idx.output
    assert (vault / ".yourcontext" / "search.sqlite").is_file()
    assert "Search Index Summary" in res_idx.output

    # `yourcontext index --rebuild --log-only`
    res_idx_log = runner.invoke(app, ["index", "--vault", str(vault), "--rebuild", "--log-only"])
    assert res_idx_log.exit_code == 0, res_idx_log.output
    idx_payload = json.loads(res_idx_log.output.strip())
    assert idx_payload["ok"] is True
    assert idx_payload["command"] == "index"
    assert idx_payload["units"] > 0
    assert idx_payload["claims"] == 4

    # 2. `yourcontext profile`
    out_dir = tmp_path / "profile_out"
    res_prof = runner.invoke(
        app,
        [
            "profile",
            "--vault",
            str(vault),
            "--tiers",
            "A,B",
            "--min-docs",
            "2",
            "--max-bytes",
            "12000",
            "--redact",
            "Acme Corp",
            "--out",
            str(out_dir),
        ],
    )
    assert res_prof.exit_code == 0, res_prof.output
    assert "Core Expertise" in res_prof.output
    assert (out_dir / "profile.share-safe.md").is_file()
    assert (out_dir / "profile.private.md").is_file()
    assert (out_dir / "profile.json").is_file()
    share_safe_text = (out_dir / "profile.share-safe.md").read_text(encoding="utf-8")
    assert "jane.doe@acmecorp.example" not in share_safe_text
    assert "C:\\Users\\alice" not in share_safe_text

    # `yourcontext profile --log-only`
    res_prof_log = runner.invoke(
        app, ["profile", "--vault", str(vault), "--out", str(out_dir), "--log-only"]
    )
    assert res_prof_log.exit_code == 0, res_prof_log.output
    prof_payload = json.loads(res_prof_log.output.strip())
    assert prof_payload["ok"] is True
    assert prof_payload["command"] == "profile"
    assert prof_payload["docs_scanned"] == 4

    # 3. `yourcontext mcp --print-config`
    res_mcp = runner.invoke(app, ["mcp", "--vault", str(vault), "--print-config"])
    assert res_mcp.exit_code == 0, res_mcp.output
    mcp_cfg = json.loads(res_mcp.output)
    assert "mcpServers" in mcp_cfg
    server_entry = mcp_cfg["mcpServers"]["yourcontext"]
    assert server_entry["command"] == "yourcontext"
    assert str(vault.resolve()) in server_entry["args"]

    # 4. `yourcontext alias --add` & `--list`
    res_alias_add = runner.invoke(
        app,
        ["alias", "--vault", str(vault), "--add", "Project Orion", "--category", "PROJECT"],
    )
    assert res_alias_add.exit_code == 0, res_alias_add.output
    assert "[PROJECT-001]" in res_alias_add.output

    res_alias_list = runner.invoke(app, ["alias", "--vault", str(vault), "--list"])
    assert res_alias_list.exit_code == 0, res_alias_list.output
    assert "[ORG-001]" in res_alias_list.output
    assert "[PERSON-001]" in res_alias_list.output
    assert "[PROJECT-001]" in res_alias_list.output
    assert "Project Orion" in res_alias_list.output


def test_ui_memory_workspace_routes_auth_and_zero_leak(tmp_path: Path) -> None:
    vault = _seed_v2_vault(tmp_path)

    # Seed one MCP audit record so /api/mcp-config reports non-zero audit stats.
    PrivacyFirewall.audit_log(
        vault,
        tool="search_context",
        query_hash=hash_query("rust async"),
        bytes_out=512,
        redactions={"emails": 1, "paths": 2},
        alias_hits=2,
    )

    forbidden_substrings = (
        "Jane Doe",
        "Acme Corp",
        "jane.doe@acmecorp.example",
        "C:\\Users\\alice",
        "/home/alice/secrets",
        "supersecrettokenvalue1234567890",
        "10_archive/anthropic-chats/doc_rust_",
    )

    with LocalUiServer(port=0) as srv:
        headers = {"X-YourContext-Token": srv.auth_token}
        with httpx.Client(base_url=srv.url, trust_env=False, timeout=15.0) as client:
            # Verify index HTML exposes Memory Workspace and preserves CSP (no inline handlers)
            r_home = client.get("/")
            assert r_home.status_code == 200
            assert "Memory Workspace" in r_home.text
            assert not re.search(r"\bon(?:click|change|input|submit)=", r_home.text, re.IGNORECASE)

            # 1. Auth rejection without token / wrong token on all 3 new routes
            assert (
                client.post(
                    "/api/query",
                    json={"vault_dir": str(vault), "query": "rust"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/profile",
                    headers={"X-YourContext-Token": "wrong"},
                    json={"vault_dir": str(vault), "use_local_llm": False},
                ).status_code
                == 403
            )
            assert (
                client.get("/api/mcp-config", params={"vault_dir": str(vault)}).status_code == 403
            )

            # 2. POST /api/query (auto-syncs SearchIndex, scrubs PII/paths/aliases)
            r_query = client.post(
                "/api/query",
                headers=headers,
                json={
                    "vault_dir": str(vault),
                    "query": "Rust Async Architecture",
                    "limit": 12,
                    "tiers": ["A", "B"],
                },
            )
            assert r_query.status_code == 200, r_query.text
            q_data = r_query.json()
            assert isinstance(q_data["elapsed_ms"], (int, float))
            assert q_data["elapsed_ms"] >= 0.0
            assert len(q_data["hits"]) > 0
            assert isinstance(q_data["redactions"], dict)
            q_serialized = json.dumps(q_data)
            for secret in forbidden_substrings:
                assert secret not in q_serialized, f"Leaked {secret!r} in /api/query response"
            assert "[PERSON-001]" in q_data["share_safe_brief"] or "[ORG-001]" in q_data[
                "share_safe_brief"
            ]

            # 3. POST /api/profile
            r_profile = client.post(
                "/api/profile",
                headers=headers,
                json={"vault_dir": str(vault), "use_local_llm": False},
            )
            assert r_profile.status_code == 200, r_profile.text
            p_data = r_profile.json()
            assert p_data["docs_scanned"] == 4
            assert isinstance(p_data["snapshot_bullets"], list)
            assert isinstance(p_data["core_expertise"], list)
            assert isinstance(p_data["working_competence"], list)
            assert isinstance(p_data["active_interests"], list)
            assert isinstance(p_data["emerging_spikes"], list)
            assert isinstance(p_data["share_safe_markdown"], str)
            assert isinstance(p_data["redaction_counts"], dict)
            p_serialized = json.dumps(p_data)
            for secret in forbidden_substrings:
                assert secret not in p_serialized, f"Leaked {secret!r} in /api/profile response"

            # 4. GET /api/mcp-config?vault_dir=...
            r_mcp = client.get(
                "/api/mcp-config",
                headers=headers,
                params={"vault_dir": str(vault)},
            )
            assert r_mcp.status_code == 200, r_mcp.text
            m_data = r_mcp.json()
            assert "mcpServers" in m_data["config"]
            assert m_data["alias_count"] == 2
            assert m_data["audit_calls"] == 1
            assert m_data["audit_bytes_out"] == 512

            # Verify new Step 6 UI controls exist in HTML with zero inline handlers
            assert "Hybrid Semantic" in r_home.text
            assert "Portable AI Brief" in r_home.text
            assert "Privacy Alias Manager" in r_home.text

            # 5. POST /api/query with hybrid=True (graceful fallback when no embeddings)
            r_hybrid = client.post(
                "/api/query",
                headers=headers,
                json={
                    "vault_dir": str(vault),
                    "query": "Rust Async Architecture",
                    "limit": 12,
                    "tiers": ["A", "B"],
                    "hybrid": True,
                },
            )
            assert r_hybrid.status_code == 200, r_hybrid.text
            h_data = r_hybrid.json()
            assert len(h_data["hits"]) > 0
            h_serialized = json.dumps(h_data)
            for secret in forbidden_substrings:
                assert secret not in h_serialized, f"Leaked {secret!r} in hybrid /api/query"

            # 6. POST /api/brief (403 auth rejection + 200 zero-leak response)
            (vault / "20_context" / "rust-architecture.md").write_text(
                "---\nkind: topic\n---\n# Rust Async Architecture\n\n"
                "Jane Doe at Acme Corp recommends bounded channels and zero-copy framing.\n"
                "See C:\\Users\\alice\\Documents\\secret-plan.txt for internal notes.\n",
                encoding="utf-8",
            )
            assert (
                client.post(
                    "/api/brief",
                    json={"vault_dir": str(vault), "topic": "Rust Async Architecture"},
                ).status_code
                == 403
            )
            r_brief = client.post(
                "/api/brief",
                headers=headers,
                json={
                    "vault_dir": str(vault),
                    "topic": "Rust Async Architecture",
                    "max_bytes": 12000,
                    "hybrid": False,
                },
            )
            assert r_brief.status_code == 200, r_brief.text
            b_data = r_brief.json()
            assert isinstance(b_data["brief_markdown"], str)
            assert b_data["bytes_out"] > 0
            assert b_data["bytes_out"] <= 12000
            assert isinstance(b_data["redactions"], dict)
            assert b_data["alias_hits"] >= 1
            assert b_data["hits_count"] > 0
            assert "Curated Context" in b_data["brief_markdown"]
            assert "[PERSON-001]" in b_data["brief_markdown"] or "[ORG-001]" in b_data[
                "brief_markdown"
            ]
            b_serialized = json.dumps(b_data)
            for secret in forbidden_substrings:
                assert secret not in b_serialized, f"Leaked {secret!r} in /api/brief response"

            # 7. GET & POST /api/aliases (403 auth rejection + CRUD persistence)
            assert (
                client.get("/api/aliases", params={"vault_dir": str(vault)}).status_code == 403
            )
            assert (
                client.post(
                    "/api/aliases",
                    headers={"X-YourContext-Token": "wrong"},
                    json={"vault_dir": str(vault), "term": "Project Nova", "category": "PROJECT"},
                ).status_code
                == 403
            )

            r_aliases_get = client.get(
                "/api/aliases",
                headers=headers,
                params={"vault_dir": str(vault)},
            )
            assert r_aliases_get.status_code == 200, r_aliases_get.text
            aliases_initial = r_aliases_get.json()["aliases"]
            assert aliases_initial["Acme Corp"] == "[ORG-001]"
            assert aliases_initial["Jane Doe"] == "[PERSON-001]"

            r_aliases_post = client.post(
                "/api/aliases",
                headers=headers,
                json={
                    "vault_dir": str(vault),
                    "term": "Project Nova",
                    "category": "PROJECT",
                },
            )
            assert r_aliases_post.status_code == 200, r_aliases_post.text
            post_data = r_aliases_post.json()
            assert post_data["term"] == "Project Nova"
            assert post_data["pseudonym"] == "[PROJECT-001]"
            assert post_data["aliases"]["Project Nova"] == "[PROJECT-001]"

            r_aliases_after = client.get(
                "/api/aliases",
                headers=headers,
                params={"vault_dir": str(vault)},
            )
            assert r_aliases_after.status_code == 200
            assert r_aliases_after.json()["aliases"]["Project Nova"] == "[PROJECT-001]"


def test_cli_watch_once_and_brief(tmp_path: Path) -> None:
    vault = _seed_v2_vault(tmp_path)

    # 1. `yourcontext watch --once` on a synthetic live source directory
    live_dir = tmp_path / "live_notes"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "note_telemetry.md").write_text(
        "# Telemetry Note\n\n"
        "We decided to keep deterministic metrics and bounded queues in the telemetry service "
        "across all ingestion workers and background watchers.\n",
        encoding="utf-8",
    )

    res_watch = runner.invoke(
        app,
        ["watch", str(live_dir), "--vault", str(vault), "--once", "--raw-mode", "reference"],
    )
    assert res_watch.exit_code == 0, res_watch.output
    assert "Live Watch Cycle Summary" in res_watch.output

    res_watch_log = runner.invoke(
        app,
        ["watch", str(live_dir), "--vault", str(vault), "--once", "--log-only"],
    )
    assert res_watch_log.exit_code == 0, res_watch_log.output
    watch_payload = json.loads(res_watch_log.output.strip())
    assert watch_payload["ok"] is True
    assert watch_payload["command"] == "watch"
    assert watch_payload["cycles"] == 1
    assert watch_payload["index_units"] > 0

    # 2. `yourcontext brief <topic> --vault <dir>`
    (vault / "20_context" / "rust-architecture.md").write_text(
        "---\nkind: topic\n---\n# Rust Async Architecture\n\n"
        "Jane Doe at Acme Corp recommends bounded channels and zero-copy framing.\n"
        "See C:\\Users\\alice\\Documents\\secret-plan.txt for internal notes.\n",
        encoding="utf-8",
    )
    res_brief = runner.invoke(
        app,
        ["brief", "Rust Async Architecture", "--vault", str(vault), "--max-bytes", "8000"],
    )
    assert res_brief.exit_code == 0, res_brief.output
    brief_out = res_brief.output
    assert "# Portable AI Brief:" in brief_out
    assert "Curated Context" in brief_out
    assert "Vault Search Highlights" in brief_out
    assert len(brief_out.encode("utf-8")) <= 8100
    assert "[ORG-001]" in brief_out or "[PERSON-001]" in brief_out
    for secret in (
        "Jane Doe",
        "Acme Corp",
        "jane.doe@acmecorp.example",
        "C:\\Users\\alice",
        "/home/alice/secrets",
        "supersecrettokenvalue1234567890",
        "10_archive/anthropic-chats/doc_rust_",
    ):
        assert secret not in brief_out, f"Leaked {secret!r} in `yourcontext brief` output"

    # 3. `yourcontext index --embed` rejects non-loopback `--base-url` with exit code 2
    res_embed_bad = runner.invoke(
        app,
        [
            "index",
            "--vault",
            str(vault),
            "--embed",
            "--base-url",
            "https://api.example.com/v1",
        ],
    )
    assert res_embed_bad.exit_code == 2
