"""Shared synthetic fixtures for yourcontext tests (zero real user data)."""

from __future__ import annotations

import json
import threading
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest


@dataclass
class MockOpenAIServer:
    """In-process loopback OpenAI-compatible HTTP server for testing `doctor`."""

    base_url: str
    models_payload: dict[str, Any] = field(
        default_factory=lambda: {"data": [{"id": "qwen3-14b"}]}
    )
    chat_payload: dict[str, Any] = field(
        default_factory=lambda: {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"status": "ok", "items": ["synthetic"]}'},
                }
            ],
            "usage": {"completion_tokens": 24},
        }
    )
    chat_status: int = 200
    models_status: int = 200
    chat_requests: list[dict[str, Any]] = field(default_factory=list)
    chat_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None


@pytest.fixture
def mock_openai_server() -> Iterator[MockOpenAIServer]:
    state = MockOpenAIServer(base_url="")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.rstrip("/") == "/v1/models":
                body = json.dumps(state.models_payload).encode("utf-8")
                self.send_response(state.models_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_req = self.rfile.read(length) if length else b""
            if self.path.rstrip("/") == "/v1/chat/completions":
                req_json: dict[str, Any] = {}
                if raw_req:
                    try:
                        parsed = json.loads(raw_req.decode("utf-8"))
                        if isinstance(parsed, dict):
                            req_json = parsed
                    except json.JSONDecodeError:
                        pass
                state.chat_requests.append(req_json)
                resp_obj = (
                    state.chat_responder(req_json)
                    if state.chat_responder is not None
                    else state.chat_payload
                )
                body = json.dumps(resp_obj).encode("utf-8")
                self.send_response(state.chat_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    state.base_url = f"http://127.0.0.1:{port}/v1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.fixture
def synthetic_corpus(tmp_path: Path) -> Path:
    """Create a synthetic disorganized Claude context corpus on disk."""
    root = tmp_path / "synthetic_inputs"
    root.mkdir()

    conversations_payload = json.dumps(
        [
            {
                "uuid": "conv-001",
                "name": "Synthetic Chat",
                "created_at": "2026-01-10T10:00:00Z",
                "chat_messages": [
                    {"sender": "human", "text": "Hello synthetic assistant"},
                    {"sender": "assistant", "text": "Hello synthetic human"},
                ],
            }
        ],
        indent=2,
    ).encode("utf-8")

    # 1. Anthropic export zip with conversations, projects, memories, and a nested zip
    nested_zip_path = tmp_path / "_nested_tmp.zip"
    with zipfile.ZipFile(nested_zip_path, "w") as nzf:
        nzf.writestr("inner.txt", "nested payload")

    export_zip = root / "claude-export.zip"
    with zipfile.ZipFile(export_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", conversations_payload)
        zf.writestr("projects.json", json.dumps([{"uuid": "proj-1", "name": "Demo"}]))
        zf.writestr("memories.json", json.dumps([{"id": "mem-1", "text": "Use uv"}]))
        zf.writestr("nested.zip", nested_zip_path.read_bytes())

    # 2. Exact duplicate of conversations.json unpacked on disk (tests cross-zip/disk dedupe)
    unpacked = root / "unpacked_export"
    unpacked.mkdir()
    (unpacked / "conversations.json").write_bytes(conversations_payload)

    # 3. Synthetic .claude/ tree with memory, transcript, and noise dirs
    claude_dir = root / ".claude"
    (claude_dir / "memory").mkdir(parents=True)
    (claude_dir / "projects" / "demo").mkdir(parents=True)
    (claude_dir / "debug").mkdir(parents=True)
    (claude_dir / "file-history").mkdir(parents=True)
    (claude_dir / "CLAUDE.md").write_text("# Synthetic rules\nUse uv.\n", encoding="utf-8")
    (claude_dir / "memory" / "prefs.md").write_text("Prefer concise output.\n", encoding="utf-8")
    (claude_dir / "projects" / "demo" / "session.jsonl").write_text(
        '{"type":"user","text":"test"}\n{"type":"assistant","text":"ok"}\n',
        encoding="utf-8",
    )
    (claude_dir / "debug" / "trace.log").write_text("debug noise " * 50, encoding="utf-8")
    (claude_dir / "file-history" / "snap.txt").write_text("snapshot noise", encoding="utf-8")

    # 4. Loose documents, artifacts, binaries, and non-zip archives
    loose = root / "loose"
    loose.mkdir()
    (loose / "notes.md").write_text("# Notes\nSome synthetic prose.\n", encoding="utf-8")
    (loose / "report.pdf").write_bytes(b"%PDF-1.4\n%fake-pdf\n")
    (loose / "doc.docx").write_bytes(b"PK\x03\x04fake-docx")
    (loose / "script.py").write_text("print('synthetic')\n", encoding="utf-8")
    (loose / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    (loose / "old-backup.7z").write_bytes(b"7z\xbc\xaf\x27\x1cfake-7z")
    (loose / "archive.tar.gz").write_bytes(b"\x1f\x8bfake-targz")

    # 5. Corrupt zip and zip-slip zip
    (root / "broken.zip").write_bytes(b"definitely-not-a-valid-zip")
    slip_zip = root / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../../evil.txt", "should be rejected")
        zf.writestr("safe.md", "allowed member")

    return root
