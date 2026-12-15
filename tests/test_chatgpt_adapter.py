"""Frozen oracle tests for ChatGPT export ingestion, tree traversal, dedupe, and tiering."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

from yourcontext.db import ManifestDB
from yourcontext.ingest import run_ingest
from yourcontext.models import parse_frontmatter_doc
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def _build_chatgpt_conversation(
    *,
    conv_id: str,
    title: str,
    extra_turn: bool = False,
) -> dict[str, Any]:
    mapping: dict[str, Any] = {
        "root": {"id": "root", "parent": None, "children": ["u1"], "message": None},
        "u1": {
            "id": "u1",
            "parent": "root",
            "children": ["a1_abandoned", "a1_kept"],
            "message": {
                "id": "u1",
                "author": {"role": "user"},
                "create_time": 1735689600.0,
                "content": {
                    "content_type": "multimodal_text",
                    "parts": [
                        "How should we organize a local context vault?",
                        {"content_type": "image_asset_pointer", "asset_pointer": "file-service://img1"},
                    ],
                },
            },
        },
        "a1_abandoned": {
            "id": "a1_abandoned",
            "parent": "u1",
            "children": [],
            "message": {
                "id": "a1_abandoned",
                "author": {"role": "assistant"},
                "create_time": 1735689610.0,
                "content": {
                    "content_type": "text",
                    "parts": ["ABANDONED_BRANCH_SHOULD_NOT_APPEAR"],
                },
            },
        },
        "a1_kept": {
            "id": "a1_kept",
            "parent": "u1",
            "children": ["u2"] if extra_turn else [],
            "message": {
                "id": "a1_kept",
                "author": {"role": "assistant"},
                "create_time": 1735689620.0,
                "content": {
                    "content_type": "text",
                    "parts": [
                        "Use plain Markdown with YAML frontmatter and loopback-only local LLMs."
                    ],
                },
            },
        },
    }
    current_node = "a1_kept"
    update_time = 1735689620.0

    if extra_turn:
        mapping["u2"] = {
            "id": "u2",
            "parent": "a1_kept",
            "children": ["a2"],
            "message": {
                "id": "u2",
                "author": {"role": "user"},
                "create_time": 1735693200.0,
                "content": {
                    "content_type": "text",
                    "parts": ["Can we also keep human edits untouched during re-synthesis?"],
                },
            },
        }
        mapping["a2"] = {
            "id": "a2",
            "parent": "u2",
            "children": [],
            "message": {
                "id": "a2",
                "author": {"role": "assistant"},
                "create_time": 1735693210.0,
                "content": {
                    "content_type": "code",
                    "text": "# Use split-ownership fenced markers",
                },
            },
        }
        current_node = "a2"
        update_time = 1735693210.0

    return {
        "id": conv_id,
        "title": title,
        "create_time": 1735689600.0,
        "update_time": update_time,
        "current_node": current_node,
        "mapping": mapping,
    }


def test_chatgpt_export_tree_traversal_branch_selection_and_dedupe(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    older = [
        _build_chatgpt_conversation(conv_id="cgpt-001", title="Vault Design", extra_turn=False)
    ]
    newer = [
        _build_chatgpt_conversation(conv_id="cgpt-001", title="Vault Design", extra_turn=True)
    ]

    with zipfile.ZipFile(src / "chatgpt-old.zip", "w") as zf:
        zf.writestr("conversations.json", json.dumps(older))

    (src / "chatgpt-new").mkdir()
    (src / "chatgpt-new" / "conversations.json").write_text(
        json.dumps(newer), encoding="utf-8"
    )

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.errors == 0
    assert summary.superseded_count >= 1

    chatgpt_files = list((paths.archive_dir / "chatgpt-chats").glob("*.md"))
    assert len(chatgpt_files) == 1
    meta, body = parse_frontmatter_doc(chatgpt_files[0].read_text(encoding="utf-8"))
    assert meta["logical_id"] == "chatgpt_chat:cgpt-001"
    assert meta["source_type"] == "chatgpt_chat"
    assert "ABANDONED_BRANCH_SHOULD_NOT_APPEAR" not in body
    assert "Use plain Markdown with YAML frontmatter" in body
    assert "Can we also keep human edits untouched" in body
    assert "# Use split-ownership fenced markers" in body
    assert "[image omitted]" in body
    assert "file-service://img1" not in body

    # Verify superseded_sources recorded older snapshot
    db = ManifestDB(paths.manifest_db_path)
    try:
        sup = db.list_superseded_sources("chatgpt_chat:cgpt-001")
        assert len(sup) == 1
        assert "chatgpt-old.zip::conversations.json" in sup[0][3]
    finally:
        db.close()

    # Verify Stage 2 assigns Tier B to chatgpt_chat
    tier_summary = run_tier(vault)
    assert tier_summary.tier_counts["B"] == 1
    meta_after, _ = parse_frontmatter_doc(chatgpt_files[0].read_text(encoding="utf-8"))
    assert meta_after["signal_tier"] == "B"


def test_chatgpt_and_anthropic_conversations_coexist_in_same_vault(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    (src / "anthropic_backup").mkdir(parents=True)
    (src / "chatgpt_backup").mkdir(parents=True)

    anthropic_payload = [
        {
            "uuid": "anth-001",
            "name": "Anthropic Chat",
            "created_at": "2026-01-05T10:00:00Z",
            "chat_messages": [
                {"sender": "human", "text": "Use uv for Python."},
                {"sender": "assistant", "text": "Confirmed, uv only."},
            ],
        }
    ]
    chatgpt_payload = [
        _build_chatgpt_conversation(conv_id="cgpt-002", title="ChatGPT Chat", extra_turn=True)
    ]

    (src / "anthropic_backup" / "conversations.json").write_text(
        json.dumps(anthropic_payload), encoding="utf-8"
    )
    (src / "chatgpt_backup" / "conversations.json").write_text(
        json.dumps(chatgpt_payload), encoding="utf-8"
    )

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.errors == 0
    assert len(list((paths.archive_dir / "anthropic-chats").glob("*.md"))) == 1
    assert len(list((paths.archive_dir / "chatgpt-chats").glob("*.md"))) == 1


def test_chatgpt_export_handles_utf8_bom_and_missing_current_node(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    conv = _build_chatgpt_conversation(conv_id="cgpt-bom", title="BOM Chat", extra_turn=False)
    conv["current_node"] = None
    (src / "conversations.json").write_bytes(b"\xef\xbb\xbf" + json.dumps([conv]).encode("utf-8"))

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.errors == 0
    chatgpt_files = list((paths.archive_dir / "chatgpt-chats").glob("*.md"))
    assert len(chatgpt_files) == 1
    body = chatgpt_files[0].read_text(encoding="utf-8")
    assert "How should we organize a local context vault?" in body
