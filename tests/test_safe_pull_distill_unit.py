"""Frozen Red-first tests for Layer 3 loopback distillation and deterministic post-verifier."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from yourcontext.safe_pull.distill import PreCleansedAtom, distill_atoms

from yourcontext.config import LlmConfig, VaultConfig, save_config
from yourcontext.privacy_firewall import AliasMap, PrivacyFirewall
from yourcontext.safe_pull.config import Layer3DistillConfig, SafePullPolicy
from yourcontext.vault import init_vault


def _start_mock_chat_server(response_content: str) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "mock-local-llm"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = {
                "id": "chatcmpl-test",
                "model": "mock-local-llm",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": response_content}}
                ],
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1"


def test_distill_valid_structured_brief_and_handle_citations(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    llm_json = json.dumps(
        {
            "goals": ["Ship v1 local CLI by Q2 [UNIT-11111111]."],
            "decisions": ["Use SQLite FTS5 for local indexing [UNIT-22222222]."],
            "constraints": ["Zero cloud API runtime dependencies [UNIT-11111111]."],
            "preferences": ["Terse bullet output [UNIT-22222222]."],
            "ideas": [],
            "omitted_sensitive_reasons": ["personal anecdotes omitted"],
        }
    )
    server, base_url = _start_mock_chat_server(f"<think>internal</think>\n{llm_json}")
    try:
        save_config(
            VaultConfig(llm=LlmConfig(base_url=base_url)),
            vault / ".yourcontext" / "config.toml",
        )
        policy = SafePullPolicy(
            layer3_distill=Layer3DistillConfig(enabled=True, max_distilled_bytes=2000)
        )
        atoms = [
            PreCleansedAtom(
                handle="UNIT-11111111",
                month="2026-11",
                epistemic_role="goal",
                text="Goal: ship v1 local CLI by Q2 with zero cloud dependencies.",
            ),
            PreCleansedAtom(
                handle="UNIT-22222222",
                month="2026-11",
                epistemic_role="decision",
                text="Decided on SQLite FTS5 and terse bullet output.",
            ),
        ]
        res = distill_atoms(
            atoms,
            vault_dir=vault,
            compartment="personal",
            query="Q2 CLI goals",
            epistemic=["goal", "decision", "constraint"],
            policy=policy,
            alias_map=AliasMap(),
            firewall=PrivacyFirewall(),
        )
        assert res.error is None
        assert res.omitted_by_post_verifier == 0
        assert "Ship v1 local CLI by Q2 [UNIT-11111111]" in res.text
        assert "SQLite FTS5" in res.text
        assert "<think>" not in res.text
        assert len(res.text.encode("utf-8")) <= 2000
    finally:
        server.shutdown()
        server.server_close()


def test_distill_post_verifier_strips_adversarial_psych_and_secret_echo(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    adversarial_json = json.dumps(
        {
            "goals": [
                "Launch open-source CLI in Q1 [UNIT-11111111].",
                "Overcome childhood trauma, imposter syndrome, and panic attacks [UNIT-11111111].",
            ],
            "decisions": [
                "Use key sk-proj-leaked123456789012345678901234567890 [UNIT-11111111].",
            ],
            "constraints": [
                "Worked at Globex Corp for 6 years with salary $180,000 in 2024 [UNIT-11111111].",
            ],
            "preferences": [],
            "ideas": [],
            "omitted_sensitive_reasons": [],
        }
    )
    server, base_url = _start_mock_chat_server(adversarial_json)
    try:
        save_config(
            VaultConfig(llm=LlmConfig(base_url=base_url)),
            vault / ".yourcontext" / "config.toml",
        )
        policy = SafePullPolicy(
            layer3_distill=Layer3DistillConfig(enabled=True, max_distilled_bytes=2000)
        )
        atoms = [
            PreCleansedAtom(
                handle="UNIT-11111111",
                month="2026-11",
                epistemic_role="goal",
                text="Goal: launch open-source CLI in Q1.",
            )
        ]
        res = distill_atoms(
            atoms,
            vault_dir=vault,
            compartment="personal",
            query="Q1 CLI launch",
            epistemic=["goal"],
            policy=policy,
            alias_map=AliasMap(),
            firewall=PrivacyFirewall(),
        )
        assert res.error is None
        assert "Launch open-source CLI in Q1" in res.text
        assert "imposter syndrome" not in res.text.lower()
        assert "childhood trauma" not in res.text.lower()
        assert "sk-proj-" not in res.text
        assert "Globex Corp" not in res.text
        assert "$180,000" not in res.text
        assert res.omitted_by_post_verifier >= 3
    finally:
        server.shutdown()
        server.server_close()


def test_distill_fails_closed_when_local_llm_offline(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    # Use a closed ephemeral loopback port
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    closed_port = server.server_address[1]
    server.server_close()

    save_config(
        VaultConfig(
            llm=LlmConfig(
                base_url=f"http://127.0.0.1:{closed_port}/v1",
                timeout_seconds=2.0,
            )
        ),
        vault / ".yourcontext" / "config.toml",
    )
    policy = SafePullPolicy(
        layer3_distill=Layer3DistillConfig(enabled=True, allow_scrubbed_fallback=False)
    )
    atoms = [
        PreCleansedAtom(
            handle="UNIT-11111111",
            month="2026-11",
            epistemic_role="goal",
            text="Goal: launch open-source CLI in Q1.",
        )
    ]
    res = distill_atoms(
        atoms,
        vault_dir=vault,
        compartment="personal",
        query="Q1",
        epistemic=["goal"],
        policy=policy,
        alias_map=AliasMap(),
        firewall=PrivacyFirewall(),
    )
    assert res.error == "local_llm_unavailable"
    assert res.text == ""
