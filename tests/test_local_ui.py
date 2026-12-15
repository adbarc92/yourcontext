"""Frozen oracle tests for hardened loopback-only Local Web UI (`yourcontext ui`)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from unittest.mock import patch

import httpx

from yourcontext.ui import LocalUiServer


def test_local_ui_security_headers_csp_zero_cdn_and_auth_enforcement() -> None:
    with LocalUiServer(port=0) as srv:
        assert srv.url.startswith("http://127.0.0.1:")
        with httpx.Client(base_url=srv.url, trust_env=False, timeout=5.0) as client:
            # 1. Index HTML has strict CSP, no-store, injected token, and zero external CDNs
            r_home = client.get("/")
            assert r_home.status_code == 200
            csp = r_home.headers.get("content-security-policy", "")
            assert "default-src 'self'" in csp
            assert r_home.headers.get("x-frame-options") == "DENY"
            assert srv.auth_token in r_home.text
            # Must NOT load external scripts, stylesheets, or images
            assert not re.search(
                r"<(?:script|link|img)[^>]+(?:src|href)=[\"']https?://",
                r_home.text,
                flags=re.IGNORECASE,
            )

            # 2. Missing or wrong token on /api/* -> 403
            assert client.get("/api/guides").status_code == 403
            assert (
                client.get("/api/guides", headers={"X-YourContext-Token": "wrong"}).status_code
                == 403
            )

            # 3. Spoofed non-loopback Origin -> 403 even with valid token
            bad_origin = client.get(
                "/api/guides",
                headers={
                    "X-YourContext-Token": srv.auth_token,
                    "Origin": "https://evil.example.com",
                },
            )
            assert bad_origin.status_code == 403

            # 4. Valid token -> 200 with all provider guides
            good = client.get("/api/guides", headers={"X-YourContext-Token": srv.auth_token})
            assert good.status_code == 200
            guide_ids = {g["id"] for g in good.json()["guides"]}
            assert {"claude", "chatgpt", "gemini", "claude_code", "local_docs"} <= guide_ids


def test_local_ui_browse_check_path_run_job_and_safe_preview(
    tmp_path: Path,
    synthetic_corpus: Path,
) -> None:
    vault = tmp_path / "ui_vault"
    with LocalUiServer(port=0) as srv:
        headers = {"X-YourContext-Token": srv.auth_token}
        with httpx.Client(base_url=srv.url, trust_env=False, timeout=10.0) as client:
            # Browse endpoint invokes native picker + reports cloud-sync warning
            fake_onedrive = tmp_path / "OneDrive" / "Vault"
            with patch("yourcontext.ui.pick_folder", return_value=fake_onedrive):
                r_browse = client.post(
                    "/api/browse",
                    headers=headers,
                    json={"mode": "folder", "kind": "vault", "title": "Choose vault"},
                )
            assert r_browse.status_code == 200
            browse_data = r_browse.json()
            assert browse_data["path"] == str(fake_onedrive)
            assert browse_data["cloud_warning"] is not None

            # Run CPU-only pipeline job via /api/run and poll /api/job until done
            r_run = client.post(
                "/api/run",
                headers=headers,
                json={
                    "inputs": [str(synthetic_corpus)],
                    "vault": str(vault),
                    "skip_llm": True,
                    "raw_mode": "copy",
                },
            )
            assert r_run.status_code == 202

            deadline = time.monotonic() + 30.0
            job_state: dict[str, object] = {}
            while time.monotonic() < deadline:
                r_job = client.get("/api/job", headers=headers)
                assert r_job.status_code == 200
                job_state = r_job.json()
                if job_state.get("status") in {"done", "error"}:
                    break
                time.sleep(0.1)

            assert job_state.get("status") == "done", job_state
            assert (vault / ".yourcontext" / "config.toml").is_file()
            assert list((vault / "10_archive").rglob("*.md"))

            # Status endpoint reports archive docs
            r_status = client.get("/api/status", headers=headers, params={"vault": str(vault)})
            assert r_status.status_code == 200
            assert r_status.json()["archive_docs"] > 0

            # Preview allowlist blocks path traversal and serves valid CLAUDE.md
            (vault / "30_exports").mkdir(parents=True, exist_ok=True)
            (vault / "30_exports" / "CLAUDE.md").write_text("# Export OK\n", encoding="utf-8")

            r_bad = client.get(
                "/api/preview",
                headers=headers,
                params={"vault": str(vault), "file": "../.yourcontext/config.toml"},
            )
            assert r_bad.status_code in {400, 403}

            r_ok = client.get(
                "/api/preview",
                headers=headers,
                params={"vault": str(vault), "file": "CLAUDE.md"},
            )
            assert r_ok.status_code == 200
            assert "# Export OK" in r_ok.json()["content"]
