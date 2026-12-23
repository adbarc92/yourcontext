"""Frozen tests for UI & review_api legacy vault support and zero-title share-safe views."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx

from yourcontext.ui import LocalUiServer
from yourcontext.vault import init_vault


def _build_vault(vault: Path, *, legacy_ctxvault: bool = False) -> Path:
    init_vault(vault, use_git=False)
    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (chat_dir / "chat-001.md").write_text(
        """---
id: doc-001
logical_id: chat-001
source_type: anthropic_chat
created_at: 2026-11-10T12:00:00Z
updated_at: 2026-11-10T12:30:00Z
title: PrivateCodenameAlpha architecture review
signal_tier: A
token_estimate: 120
needs_ocr: false
---
## Human (2026-11-10T12:00:00Z)
Should we use SQLite WAL mode for local search performance?
""",
        encoding="utf-8",
    )
    ctx_dir = vault / "20_context" / "topics"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    (ctx_dir / "email-notes.md").write_text(
        "---\ntitle: Email Hygiene\n---\n"
        "<!-- yourcontext:begin -->\n"
        "Archive old email threads weekly.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    (ctx_dir / "PrivateStemTopic.md").write_text(
        "---\ntitle: SQLite Notes\n---\n"
        "<!-- yourcontext:begin -->\n"
        "Use SQLite WAL mode for concurrent reads.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    if legacy_ctxvault:
        shutil.move(str(vault / ".yourcontext"), str(vault / ".ctxvault"))
    return vault


def test_ui_supports_legacy_ctxvault_status_and_preview(tmp_path: Path) -> None:
    vault = _build_vault(tmp_path / "legacy-vault", legacy_ctxvault=True)
    with LocalUiServer(workspace_root=tmp_path) as server:
        headers = {"X-YourContext-Token": server.token}
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            r_status = client.get(
                "/api/status", headers=headers, params={"vault_dir": str(vault)}
            )
            assert r_status.status_code == 200, r_status.text
            status_data = r_status.json()
            assert status_data["initialized"] is True

            r_review = client.get(
                "/api/review/summary", headers=headers, params={"vault_dir": str(vault)}
            )
            assert r_review.status_code == 200, r_review.text


def test_ui_query_and_brief_omit_raw_titles_and_use_word_boundaries(tmp_path: Path) -> None:
    vault = _build_vault(tmp_path / "vault", legacy_ctxvault=False)
    with LocalUiServer(workspace_root=tmp_path) as server:
        headers = {"X-YourContext-Token": server.token}
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            # /api/query must NEVER emit raw hit.title
            r_query = client.post(
                "/api/query",
                headers=headers,
                json={
                    "vault_dir": str(vault),
                    "query": "SQLite WAL",
                    "limit": 10,
                    "tiers": ["A", "B"],
                },
            )
            assert r_query.status_code == 200, r_query.text
            q_json = json.dumps(r_query.json())
            assert "PrivateCodenameAlpha" not in q_json

            # /api/brief must use word boundaries ("ai" must NOT match "email")
            r_brief_ai = client.post(
                "/api/brief",
                headers=headers,
                json={"vault_dir": str(vault), "topic": "ai", "max_bytes": 4096},
            )
            assert r_brief_ai.status_code == 200, r_brief_ai.text
            assert "email threads" not in r_brief_ai.json()["brief"].lower()

            # /api/brief matching SQLite must NOT leak filename stem, frontmatter, or hit.title
            r_brief = client.post(
                "/api/brief",
                headers=headers,
                json={"vault_dir": str(vault), "topic": "SQLite WAL", "max_bytes": 4096},
            )
            assert r_brief.status_code == 200, r_brief.text
            brief_text = r_brief.json()["brief"]
            assert "SQLite WAL" in brief_text
            assert "PrivateCodenameAlpha" not in brief_text
            assert "PrivateStemTopic" not in brief_text
            assert "yourcontext:begin" not in brief_text
