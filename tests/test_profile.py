"""Tests for the deterministic zero-leak personal profiler (`yourcontext.profile`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from yourcontext.llm import LlmClientError, LocalLlmClient
from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.profile import ProfileOptions, _PolishedSnapshot, build_profile
from yourcontext.security import LoopbackError


def _write_md(path: Path, metadata: dict[str, object], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_frontmatter_doc(metadata, body), encoding="utf-8")


def _build_synthetic_vault(root: Path, *, meta_dir_name: str = ".yourcontext") -> Path:
    meta_dir = root / meta_dir_name
    meta_dir.mkdir(parents=True, exist_ok=True)

    # 1. Tier-A context doc for Core Expertise (Distributed Systems)
    _write_md(
        root / "20_context" / "topics" / "distributed-systems.md",
        {
            "id": "ctx_dist_sys",
            "kind": "topic",
            "managed_by": "mixed",
            "priority": 5,
            "summary": "Core distributed systems architecture and consensus trade-offs.",
            "updated_at": "2026-04-10T10:00:00Z",
            "tags": ["Distributed Systems", "Raft Consensus"],
        },
        (
            "# Distributed Systems\n\n"
            "Focus on fault-tolerant state machine replication, Raft consensus trade-offs, "
            "sharding invariants, and latency vs consistency benchmarks in production.\n"
            "Contact: alice.secret@example.com or C:\\Users\\Alice\\Private\\secret.py\n"
            "Internal codename: ProjectStealthCodename\n"
        ),
    )

    # 2. Multi-month archive chats for Distributed Systems (Core Expertise)
    ds_months = [
        ("2025-11-12", "doc_ds_1", "Distributed Systems: Raft Consensus Trade-offs"),
        ("2026-01-18", "doc_ds_2", "Distributed Systems: Sharding Architecture Review"),
        ("2026-03-05", "doc_ds_3", "Distributed Systems: Latency Benchmarks & Protocol Design"),
        ("2026-05-02", "doc_ds_4", "Distributed Systems: Production Postmortem & Invariants"),
    ]
    for date_str, doc_id, title in ds_months:
        _write_md(
            root / "10_archive" / "anthropic-chats" / f"{doc_id}.md",
            {
                "id": doc_id,
                "source_type": "anthropic_chat",
                "source_hash": f"hash_{doc_id}",
                "source_relpath": f"raw/{doc_id}.json",
                "created_at": f"{date_str}T09:00:00Z",
                "updated_at": f"{date_str}T10:00:00Z",
                "title": title,
                "signal_tier": "A",
                "tags": ["Distributed Systems"],
            },
            (
                "## Human\n\n"
                "Let's evaluate the architectural trade-offs for our distributed systems "
                "consensus protocol. We need strong consistency invariants, predictable "
                "throughput, and a clean ADR for the replication design decision.\n\n"
                "## Assistant\n\n"
                "Here is a comparison of leader lease vs read-index latency trade-offs.\n"
            ),
        )

    # 3. Working Competence: Rust Async (2 months, technical/design language, no context doc)
    for idx, date_str in enumerate(("2025-12-08", "2026-02-14"), start=1):
        _write_md(
            root / "10_archive" / "chatgpt-chats" / f"doc_rust_{idx}.md",
            {
                "id": f"doc_rust_{idx}",
                "source_type": "chatgpt_chat",
                "source_hash": f"hash_rust_{idx}",
                "source_relpath": f"raw/rust_{idx}.json",
                "created_at": f"{date_str}T12:00:00Z",
                "updated_at": f"{date_str}T13:00:00Z",
                "title": f"Rust Async: Concurrency Pipeline Design {idx}",
                "signal_tier": "B",
                "tags": ["Rust Async"],
            },
            (
                "## User\n\n"
                "Comparing Rust Async task scheduling strategies and backpressure "
                "architecture for our ingestion pipeline benchmark.\n\n"
                "## Assistant\n\n"
                "Bounded channels provide deterministic backpressure.\n"
            ),
        )

    # 4. Recurring Creative Interest: Analog Photography (3 months, non-technical)
    for idx, date_str in enumerate(("2025-11-20", "2026-01-25", "2026-04-04"), start=1):
        _write_md(
            root / "10_archive" / "gemini-chats" / f"doc_photo_{idx}.md",
            {
                "id": f"doc_photo_{idx}",
                "source_type": "gemini_chat",
                "source_hash": f"hash_photo_{idx}",
                "source_relpath": f"raw/photo_{idx}.json",
                "created_at": f"{date_str}T15:00:00Z",
                "updated_at": f"{date_str}T16:00:00Z",
                "title": f"Analog Photography - Film Stock & Darkroom Session {idx}",
                "signal_tier": "B",
                "tags": ["Analog Photography"],
            },
            (
                "## Human\n\n"
                "Trying medium format black and white film this weekend. Love the grain "
                "and tonal range when pushing Ilford HP5 in the home darkroom.\n\n"
                "## Assistant\n\n"
                "Rodinal stand development or HC-110 dilution B works great for HP5.\n"
            ),
        )

    # 5. Emerging Spike (latest 2 months): WebGPU Shaders
    for idx, date_str in enumerate(("2026-04-20", "2026-05-15", "2026-05-22"), start=1):
        _write_md(
            root / "10_archive" / "anthropic-chats" / f"doc_webgpu_{idx}.md",
            {
                "id": f"doc_webgpu_{idx}",
                "source_type": "anthropic_chat",
                "source_hash": f"hash_webgpu_{idx}",
                "source_relpath": f"raw/webgpu_{idx}.json",
                "created_at": f"{date_str}T11:00:00Z",
                "updated_at": f"{date_str}T12:00:00Z",
                "title": f"WebGPU Shaders: Compute Pipeline Exploration {idx}",
                "signal_tier": "B",
                "tags": ["WebGPU Shaders"],
            },
            (
                "## Human\n\n"
                "Exploring WebGPU Shaders and WGSL compute buffers for real-time particle "
                "simulation in the browser.\n\n"
                "## Assistant\n\n"
                "Use storage buffers with workgroup_size(64) for coalesced memory access.\n"
            ),
        )

    # 6. Heavy Python traceback debugging noise + PII + secrets + extra_redact_terms
    for idx in (1, 2):
        _write_md(
            root / "10_archive" / "claude-code" / f"doc_noise_{idx}.md",
            {
                "id": f"doc_noise_{idx}",
                "source_type": "claude_code",
                "source_hash": f"hash_noise_{idx}",
                "source_relpath": f"raw/noise_{idx}.jsonl",
                "created_at": "2026-05-10T08:00:00Z",
                "updated_at": "2026-05-10T09:00:00Z",
                "title": f"Fix pytest TypeError in flaky widget runner {idx}",
                "signal_tier": "B",
                "tags": ["Flaky Widget Runner"],
            },
            (
                "## User\n\n"
                "pytest FAILED with Exit code 1. My email is alice.secret@example.com, "
                "token sk-ant-api03-1234567890abcdefghijklmnop, path "
                "C:\\Users\\Alice\\Private\\secret.py, codename ProjectStealthCodename.\n\n"
                "```python\n"
                "Traceback (most recent call last):\n"
                '  File "C:\\Users\\Alice\\Private\\secret.py", line 42, in run\n'
                "    result = runner.execute(None)\n"
                "TypeError: unsupported operand type(s) for +: 'NoneType' and 'int'\n"
                "FAILED tests/test_widget.py::test_run - AssertionError\n"
                "Exit code 1\n"
                "```\n\n"
                "## Assistant\n\n"
                "```python\n"
                "def fix_it(x):\n"
                "    return 0 if x is None else x\n"
                "```\n"
            ),
        )

    # 7. Files in 30_exports/ and 90_review/ that MUST be ignored
    _write_md(
        root / "30_exports" / "CLAUDE.md",
        {"id": "exp_1", "title": "Exported Echo Topic", "tags": ["Exported Echo Topic"]},
        "# Exported Echo Topic\n\nShould never be scanned.\n",
    )
    _write_md(
        root / "90_review" / "old_review.md",
        {"id": "rev_1", "title": "Review Echo Topic", "tags": ["Review Echo Topic"]},
        "# Review Echo Topic\n\nShould never be scanned.\n",
    )

    # 8. Claims in <meta>/claims.jsonl
    claims = [
        Claim(
            id="clm_ds_1",
            doc_id="doc_ds_1",
            chunk_idx=0,
            source_archive="10_archive/anthropic-chats/doc_ds_1.md",
            subject="Distributed Systems",
            subject_kind="topic",
            kind="decision",
            statement=(
                "Chose Raft consensus with leader leases for Distributed Systems "
                "control plane; owner alice.secret@example.com."
            ),
            entities=["Raft Consensus", "ProjectStealthCodename"],
            confidence=0.92,
            valid_from="2026-01-18",
            extracted_at="2026-05-01T00:00:00Z",
            model_id="local-test",
            prompt_version="v1",
        ),
        Claim(
            id="clm_ds_2",
            doc_id="doc_ds_3",
            chunk_idx=0,
            source_archive="10_archive/anthropic-chats/doc_ds_3.md",
            subject="Distributed Systems",
            subject_kind="topic",
            kind="project_fact",
            statement="Benchmarked tail latency under network partitions.",
            entities=["Distributed Systems"],
            confidence=0.88,
            valid_from="2026-03-05",
            extracted_at="2026-05-01T00:00:00Z",
            model_id="local-test",
            prompt_version="v1",
        ),
    ]
    (meta_dir / "claims.jsonl").write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\nnot-valid-json\n",
        encoding="utf-8",
    )

    return root


def test_build_profile_classifies_buckets_and_zero_leaks(tmp_path: Path) -> None:
    vault = _build_synthetic_vault(tmp_path / "vault")
    opts = ProfileOptions(
        extra_redact_terms=["ProjectStealthCodename"],
        max_share_safe_bytes=16384,
    )

    result = build_profile(vault, opts)

    # 1 context + 4 DS + 2 Rust + 3 Photo + 3 WebGPU + 2 noise = 15 docs
    # (30_exports & 90_review skipped)
    assert result.docs_scanned == 15
    assert result.claims_scanned == 2

    core_names = {s.name for s in result.core_expertise}
    interest_names = {s.name for s in result.active_interests}
    spike_names = {s.name for s in result.emerging_spikes}
    all_names = (
        core_names
        | {s.name for s in result.working_competence}
        | interest_names
        | spike_names
    )

    assert "Distributed Systems" in core_names
    assert "Analog Photography" in interest_names
    assert "WebGPU Shaders" in spike_names

    webgpu = next(s for s in result.emerging_spikes if s.name == "WebGPU Shaders")
    assert webgpu.momentum == "rising"

    # Debugging noise and skipped directories must NOT appear in any profile bucket
    assert "Flaky Widget Runner" not in all_names
    assert "Exported Echo Topic" not in all_names
    assert "Review Echo Topic" not in all_names
    assert "2 debugging/traceback-heavy document(s)" in result.excluded_noise_summary

    # Verify all 3 output files exist under default 90_review/extracts/profile/
    assert result.private_path is not None and result.private_path.is_file()
    assert result.share_safe_path is not None and result.share_safe_path.is_file()
    assert result.json_path is not None and result.json_path.is_file()
    assert result.private_path.parent == (vault / "90_review" / "extracts" / "profile").resolve()

    private_text = result.private_path.read_text(encoding="utf-8")
    share_safe_text = result.share_safe_path.read_text(encoding="utf-8")
    json_text = result.json_path.read_text(encoding="utf-8")
    parsed_json = json.loads(json_text)

    # Private dossier retains real relative paths in its owner-only source index
    assert "10_archive/anthropic-chats/doc_ds_1.md" in private_text
    assert "[DOC-001]" in private_text

    # Zero-leak invariants for BOTH profile.share-safe.md and profile.json
    forbidden_substrings = [
        "10_archive/",
        "20_context/",
        "C:\\Users\\Alice",
        "alice.secret@example.com",
        "sk-ant-api03-",
        "ProjectStealthCodename",
    ]
    for secret in forbidden_substrings:
        assert secret not in share_safe_text
        assert secret not in json_text

    assert "[DOC-" in share_safe_text
    assert len(share_safe_text.encode("utf-8")) <= opts.max_share_safe_bytes
    assert share_safe_text == result.share_safe_markdown
    assert "private_path" not in parsed_json
    assert "share_safe_path" not in parsed_json


def test_build_profile_enforces_tight_share_safe_byte_budget(tmp_path: Path) -> None:
    vault = _build_synthetic_vault(tmp_path / "vault_budget")
    tight_budget = 512
    opts = ProfileOptions(
        extra_redact_terms=["ProjectStealthCodename"],
        max_share_safe_bytes=tight_budget,
    )

    result = build_profile(vault, opts, write_outputs=False)

    assert result.private_path is None
    assert result.share_safe_path is None
    assert result.json_path is None
    assert len(result.share_safe_markdown.encode("utf-8")) <= tight_budget
    assert "[... profile trimmed to share-safe budget ...]" in result.share_safe_markdown


def test_build_profile_empty_vault(tmp_path: Path) -> None:
    empty_vault = tmp_path / "empty_vault"
    empty_vault.mkdir()

    result = build_profile(empty_vault, out_dir=tmp_path / "out")

    assert result.docs_scanned == 0
    assert result.claims_scanned == 0
    assert result.core_expertise == []
    assert result.working_competence == []
    assert result.active_interests == []
    assert result.emerging_spikes == []
    assert len(result.snapshot_bullets) == 1
    assert result.share_safe_path is not None and result.share_safe_path.is_file()


def test_build_profile_legacy_ctxvault_dir(tmp_path: Path) -> None:
    legacy_vault = _build_synthetic_vault(tmp_path / "legacy_vault", meta_dir_name=".ctxvault")

    result = build_profile(
        legacy_vault,
        ProfileOptions(extra_redact_terms=["ProjectStealthCodename"]),
        write_outputs=False,
    )

    assert result.claims_scanned == 2
    assert any(sig.name == "Distributed Systems" for sig in result.core_expertise)


def test_build_profile_local_llm_rejects_non_loopback_and_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _build_synthetic_vault(tmp_path / "vault_llm")

    # Non-127.0.0.1 URL must fail closed
    with pytest.raises(LoopbackError):
        build_profile(
            vault,
            ProfileOptions(use_local_llm=True, base_url="https://api.example.com/v1"),
            write_outputs=False,
        )

    with pytest.raises(LoopbackError):
        build_profile(
            vault,
            ProfileOptions(use_local_llm=True, base_url="http://localhost:1234/v1"),
            write_outputs=False,
        )

    # Loopback 127.0.0.1 falls back cleanly when server is unreachable
    def _raise_unavailable(*args: object, **kwargs: object) -> object:
        raise LlmClientError("connection refused")

    monkeypatch.setattr(LocalLlmClient, "complete_json", _raise_unavailable)
    fallback_result = build_profile(
        vault,
        ProfileOptions(
            use_local_llm=True,
            base_url="http://127.0.0.1:1234/v1",
            extra_redact_terms=["ProjectStealthCodename"],
        ),
        write_outputs=False,
    )
    assert fallback_result.snapshot_bullets
    assert any("Distributed Systems" in b for b in fallback_result.snapshot_bullets)

    # Loopback 127.0.0.1 polishes snapshot bullets and sanitizes output
    def _return_polished(*args: object, **kwargs: object) -> _PolishedSnapshot:
        return _PolishedSnapshot(
            bullets=[
                "Deep systems architect focused on Distributed Systems [DOC-001] "
                "(contact alice.secret@example.com)."
            ]
        )

    monkeypatch.setattr(LocalLlmClient, "complete_json", _return_polished)
    polished_result = build_profile(
        vault,
        ProfileOptions(
            use_local_llm=True,
            base_url="http://127.0.0.1:1234/v1",
            extra_redact_terms=["ProjectStealthCodename"],
        ),
        write_outputs=False,
    )
    assert "alice.secret@example.com" not in polished_result.share_safe_markdown
    assert "[REDACTED_EMAIL]" in polished_result.snapshot_bullets[0]
