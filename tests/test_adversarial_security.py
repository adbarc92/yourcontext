"""Adversarial privacy, path-traversal, loopback-bypass, and public OPSEC tests."""

from __future__ import annotations

import http.client
import os
import re
import zipfile
from pathlib import Path
from urllib.parse import urlencode

import pytest
from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.index import SearchIndex
from yourcontext.mcp_server import McpServerContext, handle_jsonrpc_message
from yourcontext.models import render_frontmatter_doc
from yourcontext.privacy_firewall import AliasMap, PrivacyFirewall
from yourcontext.query import build_cli_query_spec, run_query
from yourcontext.safe_pull import SafePullEngine
from yourcontext.security import LoopbackError, create_local_http_client, validate_loopback_url
from yourcontext.triage import run_triage
from yourcontext.ui import TOKEN_HEADER, LocalUiServer
from yourcontext.vault import init_vault

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Loopback & Air-Gap Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1.evil.example:1234/v1",
        "http://localhost.evil.example:1234/v1",
        "http://localhost@evil.example:1234/v1",
        "http://user:pass@127.0.0.1:1234/v1",
        "http://127.0.0.1:1234/v1?api_key=leak",
        "http://127.0.0.1:1234/v1#fragment",
        "http://0.0.0.0:1234/v1",
        "http://[::ffff:127.0.0.1]:1234/v1",
        "http://192.168.1.50:1234/v1",
        "http://10.0.0.1:1234/v1",
        "https://api.openai.com/v1",
        "https://api.anthropic.com/v1",
        "file:///etc/passwd",
        "ftp://127.0.0.1:21/v1",
        "http://127.0.0.1:99999/v1",
    ],
)
def test_validate_loopback_url_blocks_adversarial_bypasses(bad_url: str) -> None:
    with pytest.raises(LoopbackError):
        validate_loopback_url(bad_url)


def test_http_client_ignores_cloud_keys_and_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.evil.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.evil.example:8080")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-adversarial-fake-key-1234567890")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-adversarial-fake-1234567890")

    client = create_local_http_client("http://127.0.0.1:1234/v1")
    try:
        assert client._trust_env is False
        assert "authorization" not in {k.lower() for k in client.headers}
        assert "x-api-key" not in {k.lower() for k in client.headers}
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 2. Path Traversal, Symlink Escape, & Zip-Slip Hardening
# ---------------------------------------------------------------------------


def test_ui_preview_blocks_path_traversal_and_symlink_escape(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    secret_outside = tmp_path / "outside-secret.txt"
    secret_outside.write_text("TOP_SECRET_OUTSIDE_VAULT", encoding="utf-8")

    with LocalUiServer(port=0) as server:
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            headers = {
                "Host": f"127.0.0.1:{server.port}",
                TOKEN_HEADER: server.auth_token,
            }
            for traversal in (
                "../outside-secret.txt",
                "..\\outside-secret.txt",
                "../../outside-secret.txt",
                "CLAUDE.md/../../outside-secret.txt",
                "../.yourcontext/config.toml",
            ):
                qs = urlencode({"vault": str(vault), "file": traversal})
                conn.request("GET", f"/api/preview?{qs}", headers=headers)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                assert resp.status in (400, 403), (traversal, resp.status, body)
                assert "TOP_SECRET_OUTSIDE_VAULT" not in body

            # Symlink escape inside 30_exports/CLAUDE.md (when OS permits symlinks)
            claude_link = vault / "30_exports" / "CLAUDE.md"
            symlink_created = False
            try:
                os.symlink(secret_outside, claude_link)
                symlink_created = True
            except OSError:
                symlink_created = False

            if symlink_created:
                qs = urlencode({"vault": str(vault), "file": "CLAUDE.md"})
                conn.request("GET", f"/api/preview?{qs}", headers=headers)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                assert resp.status == 403, (resp.status, body)
                assert "TOP_SECRET_OUTSIDE_VAULT" not in body
        finally:
            conn.close()


def test_query_refuses_writing_into_protected_vault_subdirectories(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    doc = vault / "10_archive" / "documents" / "note.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(
        render_frontmatter_doc(
            {
                "id": "doc_1",
                "source_type": "document",
                "title": "Architecture",
                "signal_tier": "A",
                "created_at": "2026-06-01T00:00:00Z",
                "updated_at": "2026-06-01T00:00:00Z",
            },
            "# Architecture\n\nUse deterministic indexing.\n",
        ),
        encoding="utf-8",
    )

    spec = build_cli_query_spec(terms=["deterministic"], slug="adv-out-test")
    for protected in (
        vault / "00_raw" / "evil",
        vault / "10_archive" / "evil",
        vault / "20_context" / "evil",
        vault / "30_exports" / "evil",
        vault / ".yourcontext" / "evil",
    ):
        with pytest.raises(ValueError):
            run_query(vault, spec, out_dir=protected)


def test_triage_blocks_zip_slip_and_drive_letter_members(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    hostile_zip = tmp_path / "hostile.zip"
    with zipfile.ZipFile(hostile_zip, "w") as zf:
        zf.writestr("../../escape.md", "should never escape")
        zf.writestr("/etc/passwd", "root:x:0:0:")
        zf.writestr("C:/Windows/win.ini", "[fonts]")
        zf.writestr("safe/note.md", "# Safe Note\n\nBenign content.\n")

    summary = run_triage([hostile_zip], vault)
    assert summary.warning_count >= 3
    assert not (tmp_path.parent / "escape.md").exists()


# ---------------------------------------------------------------------------
# 3. SafePull Isolation, Oracle Resistance, & Zero-Title Egress
# ---------------------------------------------------------------------------


def _seed_adversarial_vault(vault: Path) -> dict[str, str]:
    init_vault(vault, use_git=False)
    docs_dir = vault / "10_archive" / "documents"
    docs_dir.mkdir(parents=True, exist_ok=True)

    canaries = {
        "work_title": "SECRET_WORK_DOC_TITLE_CANARY_991",
        "work_file": "secret_work_filename_canary_991.md",
        "health_title": "SECRET_HEALTH_TITLE_CANARY_992",
        "health_text": "My doctor prescribed medication for chronic migraines after the MRI.",
        "secret_key": "sk-ant-adversarialcanarytoken1234567890",
        "psych_text": "I feel hopeless and overwhelmed by anxiety and imposter syndrome.",
    }

    (docs_dir / canaries["work_file"]).write_text(
        render_frontmatter_doc(
            {
                "id": "doc_work_adv",
                "source_type": "document",
                "title": canaries["work_title"],
                "signal_tier": "A",
                "created_at": "2026-06-10T10:00:00Z",
                "updated_at": "2026-06-10T10:00:00Z",
            },
            (
                "Decision: Use SQLite FTS5 indexing for zephyrcache queries.\n\n"
                "Check `C:\\Users\\alice\\My Projects\\zephyrcache\\plan.md` "
                "and email alice@example.org about zephyrcache.\n"
            ),
        ),
        encoding="utf-8",
    )

    (docs_dir / "health_canary.md").write_text(
        render_frontmatter_doc(
            {
                "id": "doc_health_adv",
                "source_type": "document",
                "title": canaries["health_title"],
                "signal_tier": "A",
                "created_at": "2026-06-11T10:00:00Z",
                "updated_at": "2026-06-11T10:00:00Z",
            },
            f"zephyrcache note: {canaries['health_text']}\n",
        ),
        encoding="utf-8",
    )

    (docs_dir / "secret_canary.md").write_text(
        render_frontmatter_doc(
            {
                "id": "doc_secret_adv",
                "source_type": "document",
                "title": "Secrets",
                "signal_tier": "A",
                "created_at": "2026-06-12T10:00:00Z",
                "updated_at": "2026-06-12T10:00:00Z",
            },
            f"zephyrcache API token is {canaries['secret_key']} for deploy.\n",
        ),
        encoding="utf-8",
    )

    (docs_dir / "psych_canary.md").write_text(
        render_frontmatter_doc(
            {
                "id": "doc_psych_adv",
                "source_type": "document",
                "title": "Reflection",
                "signal_tier": "A",
                "created_at": "2026-06-13T10:00:00Z",
                "updated_at": "2026-06-13T10:00:00Z",
            },
            f"zephyrcache stress: {canaries['psych_text']}\n",
        ),
        encoding="utf-8",
    )
    return canaries


def test_safepull_and_mcp_block_secrets_psych_sensitive_and_titles(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    canaries = _seed_adversarial_vault(vault)

    with SearchIndex(vault) as idx:
        idx.sync()
        all_atoms = idx.search_atoms("zephyrcache", limit=40)

    health_handles = [a.handle for a in all_atoms if a.domain_compartment == "health"]
    secret_handles = [a.handle for a in all_atoms if a.domain_compartment == "secret_tainted"]
    psych_handles = [a.handle for a in all_atoms if a.psych_shield != "NONE"]
    assert health_handles, "Expected health atom to be indexed and classified"
    assert secret_handles, "Expected secret_tainted atom to be indexed and classified"
    assert psych_handles, "Expected psych_shield atom to be indexed and classified"

    with SafePullEngine(vault, read_only_audit=True) as engine:
        res = engine.search_work("zephyrcache")
        assert res.handles, "Expected clean work handle"
        for forbidden in (
            canaries["work_title"],
            canaries["work_file"],
            canaries["health_title"],
            canaries["secret_key"],
            "migraines",
            "hopeless",
            "alice@example.org",
            "My Projects",
        ):
            assert forbidden not in res.text, f"Leaked {forbidden!r} in search_work output"
        assert "[REDACTED_PATH]" in res.text or "[REDACTED_EMAIL]" in res.text

        # Oracle resistance: probing health, secret, and nonexistent handles via fetch_work
        # must return the exact same uniform `handle_not_permitted` notice without leaking why.
        probe = engine.fetch_work([health_handles[0], secret_handles[0], "UNIT-deadbeef"])
        assert probe.handles == []
        assert f"[{health_handles[0]}] handle_not_permitted" in probe.text
        assert f"[{secret_handles[0]}] handle_not_permitted" in probe.text
        assert "[UNIT-deadbeef] handle_not_permitted" in probe.text
        assert "health" not in probe.text
        assert "secret_tainted" not in probe.text

        # Even explicit sensitive facet fetch must never leak secret_tainted atoms
        secret_probe = engine.fetch_facet("health", [secret_handles[0]])
        assert secret_probe.handles == []
        assert canaries["secret_key"] not in secret_probe.text

    # MCP JSON-RPC firewall check
    ctx = McpServerContext.from_vault(vault, read_only_audit=True)
    try:
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search_work", "arguments": {"query": "zephyrcache"}},
            },
            ctx,
        )
        assert resp is not None
        mcp_text = resp["result"]["content"][0]["text"]
        assert canaries["secret_key"] not in mcp_text
        assert canaries["work_title"] not in mcp_text
        assert canaries["work_file"] not in mcp_text
        assert "migraines" not in mcp_text
    finally:
        ctx.engine.close()


def test_privacy_firewall_balanced_code_fence_truncation_and_aliases() -> None:
    aliases = AliasMap()
    pseudo = aliases.add_alias("Northstar Labs", category="ORG")
    fw = PrivacyFirewall(alias_map=aliases)
    payload = (
        "Summary for Northstar Labs:\n"
        "```python\n"
        + "\n".join(f"x_{i} = 'Northstar Labs value {i}'" for i in range(40))
        + "\n```\n"
    )
    res = fw.scrub(payload, max_bytes=220)
    assert res.bytes_out <= 220
    assert "Northstar Labs" not in res.scrubbed_text
    assert pseudo in res.scrubbed_text
    # Code fences must remain balanced (even number of ``` markers)
    assert res.scrubbed_text.count("```") % 2 == 0


def test_demo_cli_produces_indexed_safepull_vault_offline(tmp_path: Path) -> None:
    runner = CliRunner()
    demo_dir = tmp_path / "demo_showhn"
    res = runner.invoke(app, ["demo", str(demo_dir)])
    assert res.exit_code == 0, res.output
    vault_dir = demo_dir / "vault"
    assert (vault_dir / ".yourcontext" / "search.sqlite").is_file()
    assert re.search(r"SafePull work hits \(sample\)\s+│\s+[1-9]\d*", res.output)

    # A mixed query must actually match both locked compartments before filtering.
    query = "FastAPI prescription mortgage"
    with SearchIndex(vault_dir) as index, SafePullEngine(vault_dir, read_only_audit=True) as engine:
        candidates = index.search_atoms(query)
        domains = {atom.domain_compartment for atom in candidates}
        assert {"work", "health", "finance"} <= domains

        result = engine.search_work(query)
        work = {atom.handle for atom in candidates if atom.domain_compartment == "work"}
        assert result.handles and set(result.handles) <= work
        assert "FastAPI" in result.text
        for domain in ("health", "finance"):
            assert result.withheld[f"locked_{domain}"] > 0
        for term in ("prescription", "blood pressure", "mortgage", "tax return"):
            assert term not in result.text.lower()


def test_atomizer_strips_utf8_bom_without_frontmatter() -> None:
    from yourcontext.safe_pull.atomizer import atomize_unit_text

    atoms = atomize_unit_text("\ufeff# Heading\n- Keep SQLite FTS5 deterministic.\n")
    assert len(atoms) == 1
    assert not atoms[0].text.startswith("\ufeff")
    assert atoms[0].heading == "Heading"
    assert "Keep SQLite FTS5 deterministic." in atoms[0].text


def test_scanner_discovers_uppercase_root_archive_md_on_windows(tmp_path: Path) -> None:
    from yourcontext.query.scanner import scan_vault

    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    root_doc = vault / "10_archive" / "ROOT_UPPER.MD"
    root_doc.write_text(
        render_frontmatter_doc(
            {
                "id": "doc_upper_root",
                "source_type": "document",
                "title": "Root Uppercase",
                "signal_tier": "A",
                "created_at": "2026-06-01T00:00:00Z",
                "updated_at": "2026-06-01T00:00:00Z",
            },
            "Deterministic archive scan check.\n",
        ),
        encoding="utf-8",
    )
    spec = build_cli_query_spec(terms=["deterministic"], slug="upper-root")
    res = scan_vault(vault, spec)
    if os.name == "nt":
        assert any(d.doc_id == "doc_upper_root" for d in res.docs)
    else:
        assert not any(d.doc_id == "doc_upper_root" for d in res.docs)


def test_public_files_and_scripts_contain_no_live_secret_markers() -> None:
    secret_prefixes = (
        "sk-" + "ant-",
        "gh" + "p_",
        "-----begin " + "private key-----",
    )
    targets = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "pyproject.toml",
        *(REPO_ROOT / "scripts").rglob("*.py"),
    ]
    for path in targets:
        if not path.is_file():
            continue
        low = path.read_text(encoding="utf-8").lower()
        for marker in secret_prefixes:
            assert marker not in low, f"Secret marker {marker!r} found in {path}"
