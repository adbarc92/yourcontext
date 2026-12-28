"""Frozen Red-first oracle tests for D3 100x Unified SQLite Router & User-Agnostic Retrieval.

Covers:
1. User-agnostic Domain Profiles (`work_profile`, `work_terms`, `work_globs`) and zero hardcoding.
2. Uniform `doc_status` demotion (`superseded`/`closed`/`archived`) across `search_fast`,
   `search_atoms`, `SafePullEngine.search_work`, `search_hybrid`, and `run_query`.
3. Tier-0 Progressive Router (`<8 KB` budget) via `SafePullEngine.route_topics`, MCP `route_topics`,
   and CLI `yourcontext pull route`.
4. Hot-path `sync()` decoupling (<15 ms warm query), single-query SafePull withhold SQL,
   SQLite FTS5 pre-filtering in `load_scan_from_index`, and staged semantic rerank.
"""

from __future__ import annotations

import http.server
import json
import statistics
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.config import LiveSourceConfig, VaultConfig, save_config
from yourcontext.index import SearchIndex, load_scan_from_index
from yourcontext.mcp_server import TOOL_DEFINITIONS, McpServerContext, handle_jsonrpc_message
from yourcontext.models import render_frontmatter_doc
from yourcontext.query import run_query
from yourcontext.query.scoring import score_and_extract
from yourcontext.query.spec import QueryMatching, QueryScope, QuerySpec, WeightedTerm
from yourcontext.safe_pull.classifier import LOCKED_COMPARTMENTS, classify_atom
from yourcontext.safe_pull.config import (
    ClassificationConfig,
    SafePullPolicy,
    load_safe_pull_policy,
)
from yourcontext.safe_pull.engine import SafePullEngine
from yourcontext.vault import init_vault


def _write_doc(
    path: Path,
    meta: dict[str, Any],
    body: str,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")
    return path


@contextmanager
def _mock_embed_server() -> Iterator[str]:
    """Deterministic loopback mock OpenAI embeddings server."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps({"data": [{"id": "nomic-embed-text-v1.5"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            inputs = payload.get("input", [])
            if isinstance(inputs, str):
                inputs = [inputs]
            data = []
            for idx, text in enumerate(inputs):
                low = str(text).lower()
                # Simple orthogonal 4-dim embedding for deterministic testing
                vec = [
                    1.0 if ("zircon" in low or "rollout" in low) else 0.05,
                    1.0 if ("canine" in low or "puppy" in low or "hound" in low) else 0.05,
                    1.0 if ("protocol" in low or "triage" in low) else 0.05,
                    0.1,
                ]
                data.append({"index": idx, "embedding": vec})
            body = json.dumps({"data": data, "model": "nomic-embed-text-v1.5"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 1. User-Agnostic Domain Profiles & Zero Hardcoding
# ---------------------------------------------------------------------------


def test_domain_profiles_config_round_trip(tmp_path: Path) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    (paths.meta_dir / "safe-pull.toml").write_text(
        """
[classification]
work_profile = "medical"
work_terms = ["grand rounds", "triage board"]
work_globs = ["10_archive/clinic/**"]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    policy = load_safe_pull_policy(paths.root)
    assert policy.classification.work_profile == "medical"
    assert policy.classification.work_terms == ["grand rounds", "triage board"]
    assert policy.classification.work_globs == ["10_archive/clinic/**"]


def test_general_profile_supports_non_software_work_while_failing_closed() -> None:
    policy = SafePullPolicy()
    assert policy.classification.work_profile == "general"

    # Non-software work across trades, creative/editorial, and operations must classify as work.
    trades = classify_atom(
        "Finalize the cabinetry blueprint, client deliverable checklist, and shop schedule.",
        relpath="10_archive/documents/shop-plan.md",
        layer="archive",
        policy=policy,
    )
    assert trades.domain_compartment == "work"

    editorial = classify_atom(
        "Complete the manuscript revision workflow and editorial briefing before Friday milestone.",
        relpath="10_archive/documents/editorial.md",
        layer="archive",
        policy=policy,
    )
    assert editorial.domain_compartment == "work"

    # Ambiguous non-work prose MUST still fail closed to unclassified.
    ambiguous = classify_atom(
        "The weather turned gray around noon and we walked down the avenue.",
        relpath="10_archive/documents/misc.md",
        layer="archive",
        policy=policy,
    )
    assert ambiguous.domain_compartment == "unclassified"
    assert ambiguous.domain_compartment in LOCKED_COMPARTMENTS

    # Personal health/legal/finance MUST still fail closed under general profile.
    personal_health = classify_atom(
        "My doctor reviewed my blood pressure prescription dosage at the clinic.",
        relpath="10_archive/documents/health.md",
        layer="archive",
        policy=policy,
    )
    assert personal_health.domain_compartment == "health"


def test_medical_legal_research_profiles_and_custom_work_terms_globs() -> None:
    # Medical professional profile: clinical work is 'work', secrets & psych still fail closed.
    med_policy = SafePullPolicy(classification=ClassificationConfig(work_profile="medical"))
    clinical = classify_atom(
        "Updated the clinical triage protocol, differential diagnosis checklist, "
        "and SOAP charting workflow for ward rounds.",
        relpath="10_archive/documents/ward-sop.md",
        layer="archive",
        policy=med_policy,
    )
    assert clinical.domain_compartment == "work"

    med_secret = classify_atom(
        "Clinical triage protocol key OPENAI_API_KEY=sk-proj-secret123456789012345678901234567890",
        relpath="10_archive/documents/ward-sop.md",
        layer="archive",
        policy=med_policy,
    )
    assert med_secret.domain_compartment == "secret_tainted"

    med_psych = classify_atom(
        "During ward rounds I keep spiraling with imposter syndrome "
        "and my therapist noted burnout shame.",
        relpath="10_archive/documents/ward-journal.md",
        layer="archive",
        policy=med_policy,
    )
    assert med_psych.psych_shield != "NONE"

    # Legal professional profile: legal work is 'work', hard blocks & secrets still win.
    legal_policy = SafePullPolicy(
        classification=ClassificationConfig(
            work_profile="legal",
            hard_block_globs=["10_archive/private/**"],
        )
    )
    legal_work = classify_atom(
        "Draft the motion brief, review the discovery docket, "
        "and redline the commercial contract compliance checklist.",
        relpath="10_archive/documents/matter-42.md",
        layer="archive",
        policy=legal_policy,
    )
    assert legal_work.domain_compartment == "work"

    legal_blocked = classify_atom(
        "Draft the motion brief and review the discovery docket.",
        relpath="10_archive/private/personal-case.md",
        layer="archive",
        policy=legal_policy,
    )
    assert legal_blocked.domain_compartment == "secret_tainted"

    # Research profile
    res_policy = SafePullPolicy(classification=ClassificationConfig(work_profile="research"))
    research_work = classify_atom(
        "Recorded the ablation hypothesis, statistical significance p-value table, "
        "and peer review methodology.",
        relpath="10_archive/documents/lab-notes.md",
        layer="archive",
        policy=res_policy,
    )
    assert research_work.domain_compartment == "work"

    # Custom work_terms and work_globs
    custom_policy = SafePullPolicy(
        classification=ClassificationConfig(
            work_terms=["sourdough fermentation"],
            work_globs=["10_archive/bakery/**"],
        )
    )
    by_term = classify_atom(
        "Adjusted the sourdough fermentation timing for Saturday morning loaves.",
        relpath="10_archive/documents/notes.md",
        layer="archive",
        policy=custom_policy,
    )
    assert by_term.domain_compartment == "work"

    by_glob = classify_atom(
        "Keep starter temperature steady at seventy-six degrees overnight.",
        relpath="10_archive/bakery/bench.md",
        layer="archive",
        policy=custom_policy,
    )
    assert by_glob.domain_compartment == "work"

    # Custom work_terms must NEVER override personal sensitive health signals
    work_plus_health = classify_atom(
        "After sourdough fermentation my doctor reviewed my blood pressure prescription dosage.",
        relpath="10_archive/documents/notes.md",
        layer="archive",
        policy=custom_policy,
    )
    assert work_plus_health.domain_compartment == "health"


def test_zero_hardcoded_personal_vault_names_in_src() -> None:
    src_root = Path(__file__).resolve().parents[1] / "src" / "yourcontext"
    forbidden = ("docs-" + "hub", "NEX" + "US", "Major" + "Projects")
    for py_file in src_root.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden hardcoded token {token!r} found in {py_file}"


# ---------------------------------------------------------------------------
# 2. Uniform doc_status Demotion Across All Retrieval Stacks
# ---------------------------------------------------------------------------


def test_doc_status_demotion_uniform_across_fast_atoms_safepull_hybrid_and_query(
    tmp_path: Path,
) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    body = (
        "# Zircon Rollout Architecture\n\n"
        "We decided to standardize the zircon rollout pipeline architecture with SQLite indexing.\n"
    )
    # Give superseded and closed NEWER timestamps so only doc_status can lift decided to #1.
    _write_doc(
        paths.context_dir / "a-superseded.md",
        {
            "id": "doc_superseded",
            "title": "Zircon Rollout Architecture",
            "status": "superseded",
            "updated_at": "2026-12-20T00:00:00Z",
            "signal_tier": "A",
        },
        body,
    )
    _write_doc(
        paths.context_dir / "b-closed.md",
        {
            "id": "doc_closed",
            "title": "Zircon Rollout Architecture",
            "status": "closed",
            "updated_at": "2026-12-19T00:00:00Z",
            "signal_tier": "A",
        },
        body,
    )
    _write_doc(
        paths.context_dir / "c-decided.md",
        {
            "id": "doc_decided",
            "title": "Zircon Rollout Architecture",
            "status": "decided",
            "updated_at": "2026-06-01T00:00:00Z",
            "signal_tier": "A",
        },
        body,
    )

    with SearchIndex(paths.root) as idx:
        idx.sync()

        # 2a. search_fast
        fast = idx.search_fast("zircon rollout architecture")
        assert len(fast) == 3
        assert fast[0].relpath == "20_context/c-decided.md"
        assert fast[0].score > fast[1].score

        # 2b. search_atoms (including limit=1 with 2 newer superseded/closed ahead in timestamp)
        atoms = idx.search_atoms("zircon rollout architecture", compartment="work")
        assert len(atoms) >= 3
        assert atoms[0].relpath == "20_context/c-decided.md"
        assert atoms[0].score > atoms[1].score
        top1_atom = idx.search_atoms("zircon rollout architecture", compartment="work", limit=1)
        assert len(top1_atom) == 1
        assert top1_atom[0].relpath == "20_context/c-decided.md"

        # 2c. search_hybrid (with mock embeddings where all 3 docs have identical vectors!)
        with _mock_embed_server() as base_url:
            idx.embed_missing(base_url=base_url)
            hybrid = idx.search_hybrid(
                "zircon rollout architecture",
                base_url=base_url,
                recency_weight=0.0,
                limit=5,
            )
            assert len(hybrid) == 3
            assert hybrid[0].relpath == "20_context/c-decided.md"

    # 2d. SafePullEngine.search_work
    with closing(SafePullEngine(paths.root)) as engine:
        res = engine.search_work("zircon rollout architecture", max_results=3)
        assert len(res.handles) >= 3
        fetched = engine._index.fetch_atoms_by_handles(res.handles)
        assert fetched[res.handles[0]].relpath == "20_context/c-decided.md"

    # 2e. run_query + score_and_extract (via load_scan_from_index)
    spec = QuerySpec(
        slug="status-demotion",
        scope=QueryScope(include_context=True, include_claims=False, tiers=["A", "B"]),
        matching=QueryMatching(anchors=[WeightedTerm(term="zircon", weight=3.0)]),
    )
    scan = load_scan_from_index(paths.root, spec)
    assert scan is not None
    match_set = score_and_extract(scan, spec)
    matched_ids = [m.doc.doc_id for m in match_set.matched_docs]
    assert matched_ids[0] == "doc_decided", f"Expected doc_decided first, got {matched_ids}"
    q_res = run_query(paths.root, spec)
    manifest = json.loads(q_res.outputs.manifest_json_path.read_text(encoding="utf-8"))
    assert manifest["documents"][0]["date"] == "2026-06"
    assert q_res.duplicates_collapsed == 2


# ---------------------------------------------------------------------------
# 3. Tier-0 Progressive Router (<8 KB budget, MCP + CLI)
# ---------------------------------------------------------------------------


def test_tier0_progressive_router_budget_privacy_mcp_and_cli(tmp_path: Path) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)

    # Create clean work routing docs (ROUTER, STATUS, sliced context notes) + sensitive private note
    _write_doc(
        paths.context_dir / "ROUTER.md",
        {
            "title": "Workspace Router",
            "priority": 1,
            "status": "active",
            "summary": "Top-level routing guide for platform architecture and deployment.",
            "slices": ["platform", "ops"],
            "updated_at": "2026-12-20T00:00:00Z",
        },
        "# Workspace Router\n\n"
        "Start here for platform architecture, benchmarks, and deployment playbooks.\n",
    )
    _write_doc(
        paths.context_dir / "STATUS.md",
        {
            "title": "Current Status",
            "priority": 1,
            "status": "active",
            "summary": "Active quarterly milestones and SQLite indexing roadmap.",
            "slices": ["platform"],
            "updated_at": "2026-12-21T00:00:00Z",
        },
        "# Status\n\nCurrent focus is SQLite FTS5 indexing latency optimization.\n",
    )
    # Add 80 extra context notes to verify strict <8 KB hard cap!
    for i in range(80):
        _write_doc(
            paths.context_dir / "topics" / f"work-module-{i:03d}.md",
            {
                "title": f"Work Module {i:03d}",
                "priority": 3,
                "status": "active",
                "summary": (
                    "Architecture specification and deployment checklist "
                    f"for work module {i:03d}."
                ),
                "slices": ["platform" if i % 2 == 0 else "analytics"],
                "updated_at": "2026-12-10T00:00:00Z",
            },
            f"# Work Module {i:03d}\n\n"
            f"Deployment specification and benchmark checklist for module {i:03d}.\n",
        )
    # Sensitive health note MUST NEVER appear in Tier-0 router output!
    _write_doc(
        paths.context_dir / "topics" / "private-cardiology-secret.md",
        {
            "title": "Private Cardiology Secret Diagnosis",
            "priority": 1,
            "summary": "My doctor prescribed beta blockers for heart arrhythmia.",
            "slices": ["medical-private"],
            "updated_at": "2026-12-22T00:00:00Z",
        },
        "# Private Cardiology\n\n"
        "My doctor reviewed my blood pressure prescription and lab results.\n",
    )

    live_dir = tmp_path / "external_docs"
    _write_doc(
        live_dir / "handbook.md",
        {"title": "Ops Handbook", "status": "active"},
        "# Ops Handbook\n\nRunbook architecture for production incident triage.\n",
    )
    save_config(
        VaultConfig(live_sources=[LiveSourceConfig(name="opsbook", path=str(live_dir))]),
        paths.config_path,
    )

    with SearchIndex(paths.root) as idx:
        idx.sync()

    with closing(SafePullEngine(paths.root)) as engine:
        res = engine.route_topics(max_bytes=8192)
        assert res.error is None
        assert res.bytes_out <= 8192
        assert len(res.text.encode("utf-8")) <= 8192
        assert "platform" in res.text
        assert "opsbook" in res.text
        assert "private-cardiology" not in res.text.lower()
        assert "beta blockers" not in res.text.lower()
        assert str(live_dir) not in res.text

        # Scoped query prioritizes matching work routing node
        scoped = engine.route_topics(query="SQLite indexing roadmap", max_bytes=2048)
        assert scoped.bytes_out <= 2048
        assert "STATUS" in scoped.text or "status" in scoped.text.lower()

    # MCP tool registration & JSON-RPC invocation
    tool_names = {t["name"] for t in TOOL_DEFINITIONS}
    assert "route_topics" in tool_names

    ctx = McpServerContext.from_vault(paths.root, read_only_audit=True)
    try:
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "route_topics",
                    "arguments": {"query": "platform", "max_bytes": 4096},
                },
            },
            ctx,
        )
        assert resp is not None
        assert resp["result"]["isError"] is False
        mcp_text = resp["result"]["content"][0]["text"]
        assert len(mcp_text.encode("utf-8")) <= 4096
        assert "private-cardiology" not in mcp_text.lower()
    finally:
        ctx.engine.close()

    # CLI `yourcontext pull route`
    runner = CliRunner()
    cli_res = runner.invoke(
        app, ["pull", "route", "platform", "--vault", str(paths.root), "--max-bytes", "4096"]
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert len(cli_res.output.encode("utf-8")) <= 4500
    assert "private-cardiology" not in cli_res.output.lower()


# ---------------------------------------------------------------------------
# 4. Hot-Path Decoupling (<15 ms), Single-Query SafePull, FTS5 Scan Pre-Filter
# ---------------------------------------------------------------------------


def test_warm_safepull_decouples_sync_and_hits_sub_15ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    archive_dir = paths.archive_dir / "anthropic-chats"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for i in range(250):
        _write_doc(
            archive_dir / f"doc_{i:04d}.md",
            {
                "id": f"doc_{i:04d}",
                "source_type": "anthropic_chat",
                "title": f"Architecture Note {i:04d}",
                "signal_tier": "B",
                "created_at": "2026-11-01T10:00:00Z",
                "updated_at": "2026-11-01T11:00:00Z",
            },
            "## Human\n\n"
            f"Benchmark latency optimization for sqlite indexing pipeline module_{i}.\n",
        )
    live_dir = tmp_path / "live_notes"
    for i in range(80):
        _write_doc(
            live_dir / f"live_{i:03d}.md",
            {"title": f"Live Note {i:03d}"},
            f"# Live Note {i:03d}\n\nDeployment tooling note {i}.\n",
        )
    save_config(
        VaultConfig(live_sources=[LiveSourceConfig(name="docs", path=str(live_dir))]),
        paths.config_path,
    )

    with SearchIndex(paths.root) as idx:
        idx.sync()

    with closing(SafePullEngine(paths.root, read_only_audit=True)) as engine:
        # Warm once
        first = engine.search_work("sqlite indexing pipeline")
        assert first.handles

        # Count full sync() calls on warm queries when nothing changed on disk
        sync_calls = 0
        orig_sync = engine._index.sync

        def _counting_sync(*args: Any, **kwargs: Any) -> Any:
            nonlocal sync_calls
            sync_calls += 1
            return orig_sync(*args, **kwargs)

        monkeypatch.setattr(engine._index, "sync", _counting_sync)

        times_ms: list[float] = []
        for _ in range(10):
            t0 = time.perf_counter()
            res = engine.search_work("sqlite indexing pipeline")
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            assert res.handles

        assert sync_calls == 0, f"Warm search_work should not run full sync(), got {sync_calls}"
        median_ms = statistics.median(times_ms)
        assert median_ms < 15.0, f"Warm search_work median {median_ms:.2f}ms exceeded 15ms budget"

        # Policy edit MUST still trigger re-sync automatically
        (paths.meta_dir / "safe-pull.toml").write_text(
            '[classification]\nwork_terms = ["obsidianbench"]\n', encoding="utf-8"
        )
        engine.search_work("sqlite indexing pipeline")
        assert sync_calls == 1, "Policy change must trigger sync()"


def test_safepull_search_single_query_withhold_tally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    archive_dir = paths.archive_dir / "anthropic-chats"
    archive_dir.mkdir(parents=True, exist_ok=True)
    _write_doc(
        archive_dir / "work.md",
        {
            "id": "w1",
            "source_type": "anthropic_chat",
            "title": "Work",
            "signal_tier": "A",
            "created_at": "2026-11-01T10:00:00Z",
            "updated_at": "2026-11-01T10:00:00Z",
        },
        "## Human\n\nWe decided to deploy the phoenixrouter sqlite architecture.\n",
    )
    _write_doc(
        archive_dir / "health.md",
        {
            "id": "h1",
            "source_type": "anthropic_chat",
            "title": "Health",
            "signal_tier": "B",
            "created_at": "2026-11-02T10:00:00Z",
            "updated_at": "2026-11-02T10:00:00Z",
        },
        "## Human\n\n"
        "My doctor adjusted my prescription dosage during phoenixrouter clinic visit.\n",
    )
    _write_doc(
        archive_dir / "secret.md",
        {
            "id": "s1",
            "source_type": "anthropic_chat",
            "title": "Secret",
            "signal_tier": "B",
            "created_at": "2026-11-03T10:00:00Z",
            "updated_at": "2026-11-03T10:00:00Z",
        },
        "## Human\n\nphoenixrouter OPENAI_API_KEY=sk-proj-secret123456789012345678901234567890\n",
    )

    with SearchIndex(paths.root) as idx:
        idx.sync()

    with closing(SafePullEngine(paths.root, read_only_audit=True)) as engine:
        engine._prepare()
        search_atoms_calls = 0
        orig_search_atoms = engine._index.search_atoms

        def _spy_search_atoms(*args: Any, **kwargs: Any) -> Any:
            nonlocal search_atoms_calls
            search_atoms_calls += 1
            return orig_search_atoms(*args, **kwargs)

        monkeypatch.setattr(engine._index, "search_atoms", _spy_search_atoms)
        res = engine.search_work("phoenixrouter")
        assert len(res.handles) == 1
        assert res.withheld.get("locked_health", 0) >= 1
        assert res.withheld.get("secret_tainted", 0) >= 1
        assert search_atoms_calls <= 1, (
            f"SafePull _search must not issue double search_atoms (got {search_atoms_calls})"
        )


def test_load_scan_from_index_pushes_fts5_prefilter_into_sqlite(tmp_path: Path) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    archive_dir = paths.archive_dir / "anthropic-chats"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for i in range(180):
        marker = "cobaltquantumanchor" if i < 3 else f"unrelatedtopic_{i}"
        _write_doc(
            archive_dir / f"doc_{i:04d}.md",
            {
                "id": f"doc_{i:04d}",
                "source_type": "anthropic_chat",
                "title": f"Session {i:04d}",
                "signal_tier": "B",
                "created_at": "2026-11-01T10:00:00Z",
                "updated_at": "2026-11-01T11:00:00Z",
            },
            f"## Human\n\nNotes about {marker} and architecture iteration {i}.\n",
        )

    with SearchIndex(paths.root) as idx:
        idx.sync()

    spec = QuerySpec(
        slug="fts-prefilter",
        scope=QueryScope(include_context=False, include_claims=False, tiers=["A", "B"]),
        matching=QueryMatching(anchors=[WeightedTerm(term="cobaltquantumanchor", weight=3.0)]),
    )
    scan = load_scan_from_index(paths.root, spec)
    assert scan is not None
    assert scan.docs_scanned == 180
    assert len(scan.docs) == 3, (
        f"Expected SQLite FTS5 pre-filter to materialize only 3 matching docs, got {len(scan.docs)}"
    )
    q_res = run_query(paths.root, spec)
    assert q_res.docs_matched == 3


def test_search_atoms_semantic_supports_staged_candidate_ids(tmp_path: Path) -> None:
    paths = init_vault(tmp_path / "vault", use_git=False)
    archive_dir = paths.archive_dir / "anthropic-chats"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for i in range(6):
        _write_doc(
            archive_dir / f"doc_{i}.md",
            {
                "id": f"doc_{i}",
                "source_type": "anthropic_chat",
                "title": f"Doc {i}",
                "signal_tier": "A",
                "created_at": "2026-11-01T10:00:00Z",
                "updated_at": "2026-11-01T10:00:00Z",
            },
            f"## Human\n\nWe decided on zircon rollout architecture pipeline variant {i}.\n",
        )

    with _mock_embed_server() as base_url, SearchIndex(paths.root) as idx:
        idx.sync()
        idx.embed_atoms_and_subspace(base_url=base_url)
        all_atoms = idx.search_atoms("zircon", compartment="work")
        assert len(all_atoms) >= 4
        subset_ids = [all_atoms[0].id, all_atoms[1].id]
        staged = idx.search_atoms_semantic(
            [1.0, 0.05, 0.05, 0.1],
            model_id="nomic-embed-text-v1.5",
            forbid_basis=(),
            compartment="work",
            candidate_ids=subset_ids,
            limit=10,
        )
        assert {atom.id for atom, _ in staged} <= set(subset_ids)
        assert len(staged) == 2
