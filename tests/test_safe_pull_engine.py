"""Frozen Red-first adversarial and functional tests for SQLite atom index v2 and SafePullEngine."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from yourcontext.index import SearchIndex
from yourcontext.privacy_firewall import MCP_AUDIT_FILENAME, AliasMap
from yourcontext.safe_pull.engine import SafePullEngine
from yourcontext.vault import init_vault


def _build_adversarial_vault(vault: Path) -> Path:
    init_vault(vault, use_git=False)

    # Alias map with a company name to test post-aliasing QID downgrade
    aliases = AliasMap()
    aliases.add_alias("Globex Corp", category="ORG")
    aliases.add_alias("SecretProjectOmega", category="PROJECT")
    aliases.save(vault)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pure work doc with a secret-tainted line in one turn and a clean architectural decision
    (chat_dir / "work-arch.md").write_text(
        """---
id: doc-work-1
logical_id: work-arch
source_type: anthropic_chat
created_at: 2026-11-10T10:00:00Z
updated_at: 2026-11-10T11:00:00Z
title: SecretProjectOmega indexing architecture
signal_tier: A
token_estimate: 140
needs_ocr: false
---
## Human (2026-11-10T10:00:00Z)
We decided to use SQLite FTS5 WAL mode for fast local indexing architecture.

OPENAI_API_KEY=sk-proj-secret123456789012345678901234567890

## Assistant (2026-11-10T10:01:00Z)
Our goal is to keep warm search latency under 50ms with zero runtime dependencies.
""",
        encoding="utf-8",
    )

    # 2. Mixed personal paragraph: clean Q1 goal + intimate psychological vulnerability + alias org
    (chat_dir / "personal-mixed.md").write_text(
        "---\n"
        "id: doc-personal-1\n"
        "logical_id: personal-mixed\n"
        "source_type: anthropic_chat\n"
        "created_at: 2026-11-12T10:00:00Z\n"
        "updated_at: 2026-11-12T11:00:00Z\n"
        "title: Private diary about family and launch fears\n"
        "signal_tier: B\n"
        "token_estimate: 160\n"
        "needs_ocr: false\n"
        "---\n"
        "## Human (2026-11-12T10:00:00Z)\n"
        "My goal for Q1 is to ship the minimal open-source release while leaving Globex Corp "
        "cleanly. I keep spiraling with imposter syndrome and self-sabotage whenever I think "
        "about launching and my therapist linked it to childhood shame.\n\n"
        "My mother called on 2026-11-11 about our family holiday dinner plans.\n",
        encoding="utf-8",
    )

    # 3. Finance doc (locked compartment) with exact dollar amounts
    (chat_dir / "finance-plan.md").write_text(
        """---
id: doc-finance-1
logical_id: finance-plan
source_type: anthropic_chat
created_at: 2026-11-15T10:00:00Z
updated_at: 2026-11-15T11:00:00Z
title: Tax planning and S-Corp quarterly budget
signal_tier: B
token_estimate: 120
needs_ocr: false
---
## Human (2026-11-15T10:00:00Z)
My goal is to keep quarterly tax reserves set aside for our S-Corp filing with the CPA.

My net worth and mortgage balance changed by $42,500 on 2026-11-14.
""",
        encoding="utf-8",
    )

    # 4. Health doc (locked compartment)
    (chat_dir / "health-notes.md").write_text(
        """---
id: doc-health-1
logical_id: health-notes
source_type: anthropic_chat
created_at: 2026-11-16T10:00:00Z
updated_at: 2026-11-16T11:00:00Z
title: Doctor clinic blood pressure follow-up
signal_tier: B
token_estimate: 90
needs_ocr: false
---
## Human (2026-11-16T10:00:00Z)
My doctor reviewed my blood pressure prescription dosage at the clinic.
""",
        encoding="utf-8",
    )

    # 5. Context notes: one clean work note, one sensitive health context note
    ctx_dir = vault / "20_context" / "topics"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    (ctx_dir / "sqlite-indexing.md").write_text(
        "---\ntitle: SQLite Indexing\nupdated_at: 2026-11-18T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "We prefer SQLite FTS5 with unicode61 tokenization for architecture search.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    (ctx_dir / "medical-private-history.md").write_text(
        "---\ntitle: Medical History\nupdated_at: 2026-11-18T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "My doctor prescribed daily blood pressure medication after clinic lab blood-work.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )

    return vault


def test_mixed_paragraph_goal_extracted_while_psych_clause_withheld(tmp_path: Path) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    engine = SafePullEngine(vault)

    # Work search must NOT leak personal/health/finance docs or secrets
    work_res = engine.search_work("Q1 release imposter syndrome")
    assert "imposter syndrome" not in work_res.text.lower()
    assert "self-sabotage" not in work_res.text.lower()
    assert "sk-proj-" not in work_res.text

    # Facet search on personal compartment with epistemic=["goal"] finds the Q1 goal handle
    facet_search = engine.search_facet(
        "personal",
        "Q1 open-source release",
        epistemic=["goal"],
    )
    assert len(facet_search.handles) >= 1
    assert "Q1" in facet_search.text
    assert "imposter syndrome" not in facet_search.text.lower()
    assert "childhood shame" not in facet_search.text.lower()
    assert "Globex Corp" not in facet_search.text

    # Fetch that handle -> returns goal pseudonymized, excises psych sibling, counts withheld
    facet_fetch = engine.fetch_facet(
        "personal",
        facet_search.handles[:1],
        epistemic=["goal"],
    )
    assert "Q1" in facet_fetch.text
    assert "[ORG-001]" in facet_fetch.text
    assert "Globex Corp" not in facet_fetch.text
    assert "imposter syndrome" not in facet_fetch.text.lower()
    assert "therapist" not in facet_fetch.text.lower()
    assert facet_fetch.withheld.get("psych_shield", 0) >= 1


def test_cross_compartment_handle_smuggling_returns_uniform_non_oracle_error(
    tmp_path: Path,
) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    engine = SafePullEngine(vault)

    fin_search = engine.search_facet("finance", "tax reserves S-Corp", epistemic=["goal"])
    assert len(fin_search.handles) >= 1
    fin_handle = fin_search.handles[0]

    # Passing finance handle to fetch_work -> uniform handle_not_permitted
    smuggle_work = engine.fetch_work([fin_handle])
    fake_work = engine.fetch_work(["UNIT-deadbeef"])
    assert "handle_not_permitted" in smuggle_work.text
    assert "S-Corp" not in smuggle_work.text
    assert "finance" not in smuggle_work.text.lower()
    assert "handle_not_permitted" in fake_work.text

    # Passing finance handle to fetch_facet(compartment="health") -> uniform non-oracle notice
    smuggle_cross = engine.fetch_facet("health", [fin_handle])
    fake_cross = engine.fetch_facet("health", ["UNIT-deadbeef"])
    assert "handle_not_permitted" in smuggle_cross.text
    assert "S-Corp" not in smuggle_cross.text
    assert "finance" not in smuggle_cross.text.lower()
    assert "handle_not_permitted" in fake_cross.text

    # secret_tainted or wildcard compartments rejected
    bad_comp = engine.search_facet("secret_tainted", "key")
    assert bad_comp.error is not None
    bad_wild = engine.search_facet("all", "goal")
    assert bad_wild.error is not None


def test_budget_immutability_clamps_max_bytes_and_handles(tmp_path: Path) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        """
[budgets]
max_search_bytes = 600
max_fetch_bytes = 700
max_sensitive_bytes = 500
max_handles_per_fetch = 1
""",
        encoding="utf-8",
    )
    engine = SafePullEngine(vault)

    # Caller requests 65536 bytes -> strictly clamped to 600 bytes
    res = engine.search_work("SQLite FTS5 architecture", max_results=20, max_bytes=65536)
    assert res.bytes_out <= 600
    assert len(res.text.encode("utf-8")) <= 600

    # Caller requests multiple handles -> clamped to max_handles_per_fetch=1
    if len(res.handles) >= 1:
        f_res = engine.fetch_work(
            [res.handles[0], "UNIT-11111111", "UNIT-22222222"],
            max_bytes=65536,
        )
        assert f_res.bytes_out <= 700
        assert len(f_res.text.encode("utf-8")) <= 700


def test_qid_post_aliasing_downgrade_and_session_budget_exhaustion(tmp_path: Path) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    # Set tight QID session budget = 1
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        """
[budgets]
max_qid_points_per_session = 1
""",
        encoding="utf-8",
    )
    # Add two distinct career notes each with a coarsenable LOW-QID cue (single coarsened figure)
    chat_dir = vault / "10_archive" / "anthropic-chats"
    for i in (1, 2):
        (chat_dir / f"career-qid-{i}.md").write_text(
            f"""---
id: doc-career-qid-{i}
logical_id: career-qid-{i}
source_type: anthropic_chat
created_at: 2026-11-2{i}T10:00:00Z
updated_at: 2026-11-2{i}T11:00:00Z
title: Career interview offer note {i}
signal_tier: B
token_estimate: 80
needs_ocr: false
---
## Human (2026-11-2{i}T10:00:00Z)
During recruiter interview prep my goal was a target bonus of $15,000 for offer option {i}.
""",
            encoding="utf-8",
        )

    engine = SafePullEngine(vault)
    # Searching returns at most 1 LOW-QID handle; second is withheld by qid_budget
    res = engine.search_facet("career", "recruiter interview target bonus", max_results=5)
    assert res.qid_points_used == 1
    assert res.qid_points_remaining == 0
    assert res.withheld.get("qid_budget", 0) >= 1
    assert "$15,000" not in res.text
    assert "$10k-$100k" in res.text

    # Fetching the already-charged handle costs 0 extra points (handle-deduplicated!)
    fetch_same = engine.fetch_facet("career", res.handles[:1])
    assert fetch_same.qid_points_used == 1
    assert "handle_not_permitted" not in fetch_same.text


def test_zero_title_zero_path_zero_secret_in_output_and_audit_log(tmp_path: Path) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    engine = SafePullEngine(vault)

    res = engine.search_work("SQLite FTS5 indexing architecture")
    assert len(res.handles) >= 1
    assert "SecretProjectOmega" not in res.text
    assert "work-arch" not in res.text
    assert "sk-proj-" not in res.text
    assert str(vault) not in res.text
    assert "10_archive" not in res.text

    fetch = engine.fetch_work(res.handles[:1])
    assert "SecretProjectOmega" not in fetch.text
    assert "sk-proj-" not in fetch.text
    assert str(vault) not in fetch.text

    # Audit log written and free of secrets/vault paths/raw queries
    audit_path = vault / ".yourcontext" / MCP_AUDIT_FILENAME
    assert audit_path.is_file()
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "SecretProjectOmega" not in audit_text
    assert "sk-proj-" not in audit_text
    assert str(vault) not in audit_text
    lines = [json.loads(ln) for ln in audit_text.splitlines() if ln.strip()]
    assert len(lines) >= 2


def test_fetch_facet_does_not_expand_unsolicited_siblings_and_counts_withheld(
    tmp_path: Path,
) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    engine = SafePullEngine(vault)

    s_res = engine.search_facet("personal", "Q1 open-source release", epistemic=["goal"])
    assert len(s_res.handles) == 1
    f_res = engine.fetch_facet("personal", s_res.handles, epistemic=["goal"])
    # Must NOT pull the unrelated family holiday paragraph
    assert "holiday dinner" not in f_res.text.lower()
    assert f_res.withheld.get("psych_shield", 0) >= 1


def test_schema_v1_database_migrates_cleanly_to_v2(tmp_path: Path) -> None:
    vault = _build_adversarial_vault(tmp_path / "vault")
    db_path = vault / ".yourcontext" / "search.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO index_meta (key, value) VALUES ('schema_version', '1')")
        conn.commit()
    finally:
        conn.close()

    with SearchIndex(vault) as idx:
        stats = idx.sync()
        assert stats.units_indexed >= 4
        check = sqlite3.connect(db_path)
        try:
            ver = check.execute(
                "SELECT value FROM index_meta WHERE key = 'schema_version'"
            ).fetchone()
            assert ver is not None and int(ver[0]) >= 2
            atom_count = check.execute("SELECT COUNT(*) FROM indexed_atoms").fetchone()[0]
            assert atom_count >= 6
        finally:
            check.close()


def test_review_regressions_claim_hard_block_goal_decimal_heading_and_empty_distill(
    tmp_path: Path,
) -> None:
    import pytest
    from pydantic import ValidationError

    from yourcontext.safe_pull.atomizer import atomize_unit_text
    from yourcontext.safe_pull.classifier import classify_atom
    from yourcontext.safe_pull.config import SafePullPolicy
    from yourcontext.safe_pull.distill import DistilledBrief
    from yourcontext.safe_pull.qid import coarsen_text

    # 1. Claims inherit hard_block_globs from claim.source_archive
    vault = _build_adversarial_vault(tmp_path / "vault")
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        '[classification]\nhard_block_globs = ["10_archive/documents/taxes-*"]\n',
        encoding="utf-8",
    )
    claim = {
        "id": "claim-tax-1",
        "doc_id": "doc-tax-1",
        "chunk_idx": 0,
        "source_archive": "10_archive/documents/taxes-2025.md",
        "subject": "SQLite",
        "subject_kind": "topic",
        "kind": "decision",
        "statement": "Use SQLite architecture for tax ledger backup.",
        "entities": ["SQLite"],
        "confidence": 0.9,
        "valid_from": "2026-11-10",
        "evidence_quote": "tax ledger backup",
        "extracted_at": "2026-11-10T13:00:00Z",
        "model_id": "test",
        "prompt_version": "v1",
    }
    (vault / ".yourcontext" / "claims.jsonl").write_text(
        json.dumps(claim) + "\n", encoding="utf-8"
    )
    engine = SafePullEngine(vault)
    res = engine.search_work("tax ledger backup")
    assert "tax ledger backup" not in res.text
    assert res.withheld.get("secret_tainted", 0) >= 1

    # 2. "want to ship" classified as goal
    cls = classify_atom(
        "I want to ship the API by Q1.",
        relpath="20_context/topics/roadmap.md",
        layer="context",
        policy=SafePullPolicy(),
    )
    assert cls.epistemic_role == "goal"

    # 3. Decimal scaled currency ($0.05m -> $50k -> $10k-$100k, not $100k+)
    assert "$10k-$100k" in coarsen_text("Budget was $0.05m.", compartment="finance")

    # 4. Short heading "API" is not dropped due to substring in "Rapid"
    atoms = atomize_unit_text("### API\n- Rapid rollout.\n")
    assert any(a.text.startswith("API:") for a in atoms)

    # 5. Empty JSON object fails DistilledBrief validation
    with pytest.raises(ValidationError):
        DistilledBrief.model_validate({})

