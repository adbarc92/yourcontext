"""Frozen Red-first tests for safe_pull policy config, vault pointer, atomizer, and QID module."""

from __future__ import annotations

from pathlib import Path

import pytest

from yourcontext.safe_pull.atomizer import (
    atomize_claim,
    atomize_unit_text,
    compute_atom_handle,
)
from yourcontext.safe_pull.config import (
    HARD_CEILINGS,
    SafePullPolicy,
    load_safe_pull_policy,
    resolve_pull_vault,
    set_default_vault_pointer,
)
from yourcontext.safe_pull.qid import (
    SessionQidBudget,
    assess_qid,
    coarsen_text,
    reset_session_budget,
)
from yourcontext.vault import init_vault


def test_policy_defaults_and_hard_ceiling_clamping(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    # Defaults when safe-pull.toml is absent
    default_policy = load_safe_pull_policy(vault)
    assert isinstance(default_policy, SafePullPolicy)
    assert default_policy.budgets.max_search_bytes == 2500
    assert default_policy.budgets.max_fetch_bytes == 5000
    assert default_policy.budgets.max_sensitive_bytes == 3000
    assert default_policy.budgets.max_handles_per_fetch == 3
    assert default_policy.budgets.max_qid_points_per_session == 6
    assert default_policy.layer2_subspace.enabled is False
    assert default_policy.layer3_distill.enabled is False
    assert default_policy.layer3_distill.allow_scrubbed_fallback is False

    # Inflated config values must be clamped to immutable hard ceilings
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        """
[budgets]
max_search_bytes = 99999
max_fetch_bytes = 99999
max_sensitive_bytes = 99999
max_handles_per_fetch = 99
max_qid_points_per_session = 99
strict_amount_redaction = true

[classification.folder_overrides]
"10_archive/obsidian/journal/**" = "personal"
""",
        encoding="utf-8",
    )
    clamped = load_safe_pull_policy(vault)
    assert clamped.budgets.max_search_bytes == HARD_CEILINGS["max_search_bytes"] == 4096
    assert clamped.budgets.max_fetch_bytes == HARD_CEILINGS["max_fetch_bytes"] == 8192
    assert clamped.budgets.max_sensitive_bytes == HARD_CEILINGS["max_sensitive_bytes"] == 4096
    assert clamped.budgets.max_handles_per_fetch == HARD_CEILINGS["max_handles_per_fetch"] == 5
    assert (
        clamped.budgets.max_qid_points_per_session
        == HARD_CEILINGS["max_qid_points_per_session"]
        == 12
    )
    assert clamped.budgets.strict_amount_redaction is True
    assert clamped.classification.folder_overrides["10_archive/obsidian/journal/**"] == "personal"


def test_vault_pointer_resolution_precedence_cli_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v_cli = tmp_path / "vault_cli"
    v_env = tmp_path / "vault_env"
    v_ptr = tmp_path / "vault_ptr"
    for v in (v_cli, v_env, v_ptr):
        init_vault(v, use_git=False)

    pointer_file = tmp_path / "home_yc" / "default-vault"
    set_default_vault_pointer(v_ptr, pointer_file=pointer_file)
    assert pointer_file.is_file()

    # 1. CLI wins over env and pointer
    monkeypatch.setenv("YOURCONTEXT_VAULT", str(v_env))
    assert resolve_pull_vault(v_cli, pointer_file=pointer_file) == v_cli.resolve()

    # 2. Env wins over pointer when CLI is None
    assert resolve_pull_vault(None, pointer_file=pointer_file) == v_env.resolve()

    # 3. Pointer file used when CLI and env absent
    monkeypatch.delenv("YOURCONTEXT_VAULT", raising=False)
    assert resolve_pull_vault(None, pointer_file=pointer_file) == v_ptr.resolve()


def test_atomizer_preserves_tables_lists_splits_clauses_and_strips_fences() -> None:
    raw = """---
title: Ignored frontmatter
---
<!-- yourcontext:begin -->
[tool_use: Read path=/secret/file.py]

### Architecture Decisions

We decided to ship v1 with zero external runtime dependencies. I feel terrified of failing.

- Keep SQLite FTS5 as the primary local index
- Enforce loopback-only HTTP with trust_env=False

| Option | Latency | Dependencies |
| --- | --- | --- |
| Layer 1 | 5ms | 0 |
| Layer 2 | 25ms | 0 |
| Layer 3 | 1500ms | 0 |

```python
print("code sample")
```
<!-- yourcontext:end -->
"""
    atoms_work = atomize_unit_text(raw, heading="Top", keep_code_blocks=True)
    texts_work = [a.text for a in atoms_work]
    combined_work = "\n".join(texts_work)

    # Frontmatter, fence comments, and tool blocks stripped
    assert "Ignored frontmatter" not in combined_work
    assert "yourcontext:begin" not in combined_work
    assert "tool_use" not in combined_work

    # Separate sentences from same paragraph share paragraph_group
    goal_atoms = [a for a in atoms_work if "zero external runtime dependencies" in a.text]
    psych_atoms = [a for a in atoms_work if "terrified of failing" in a.text]
    assert len(goal_atoms) == 1
    assert len(psych_atoms) == 1
    assert goal_atoms[0].atom_idx != psych_atoms[0].atom_idx
    assert goal_atoms[0].paragraph_group == psych_atoms[0].paragraph_group

    # List items preserve parent subheading context
    list_atoms = [a for a in atoms_work if "SQLite FTS5" in a.text]
    assert len(list_atoms) == 1
    assert "Architecture Decisions" in list_atoms[0].text

    # Markdown table preserved intact in a single table atom
    table_atoms = [a for a in atoms_work if a.has_table]
    assert len(table_atoms) == 1
    assert "| Layer 1 | 5ms | 0 |" in table_atoms[0].text
    assert "| Layer 3 | 1500ms | 0 |" in table_atoms[0].text

    # Code block kept for work, stripped for non-work
    assert any(a.has_code for a in atoms_work)
    atoms_non_work = atomize_unit_text(raw, heading="Top", keep_code_blocks=False)
    assert not any("print(" in a.text for a in atoms_non_work)

    # Claim atomization
    claim_atom = atomize_claim(
        "Prefer local-first tools.", subject="tooling", kind="preference"
    )
    assert claim_atom.is_claim is True
    assert claim_atom.claim_kind == "preference"
    assert "local-first tools" in claim_atom.text


def test_compute_atom_handle_is_salted_stable_and_opaque() -> None:
    h1 = compute_atom_handle("salt-aaa", "doc-secret-name", 0, 1)
    h2 = compute_atom_handle("salt-aaa", "doc-secret-name", 0, 1)
    h3 = compute_atom_handle("salt-bbb", "doc-secret-name", 0, 1)
    h4 = compute_atom_handle("salt-aaa", "doc-secret-name", 0, 2)

    assert h1 == h2
    assert h1 != h3
    assert h1 != h4
    assert h1.startswith("UNIT-")
    assert len(h1) == 13
    assert "secret" not in h1.lower()


def test_qid_detection_coarsening_and_strict_amount_redaction() -> None:
    # Concrete biographical quasi-identifiers trigger HIGH risk
    bio = (
        "I worked at Globex Corp for 6 years after graduating from State University in 2016 "
        "and my salary was $145,000 while living in Austin, TX on 2024-05-19."
    )
    assessment = assess_qid(bio, compartment="career")
    assert assessment.risk == "HIGH"
    assert len(assessment.tags) >= 2

    # Coarsening dates and amounts
    coarsened_band = coarsen_text(
        "Bonus on 2025-03-14 was $18,500 and rent was $2,400.",
        compartment="finance",
        strict_amount_redaction=False,
    )
    assert "2025-03-14" not in coarsened_band
    assert "2025-Q1" in coarsened_band
    assert "$18,500" not in coarsened_band
    assert "$10k-$100k" in coarsened_band

    coarsened_strict = coarsen_text(
        "Bonus on 2025-03-14 was $18,500.",
        compartment="finance",
        strict_amount_redaction=True,
    )
    assert "[REDACTED_AMOUNT]" in coarsened_strict
    assert "$18,500" not in coarsened_strict

    # Work compartment dates coarsen to YYYY-MM (not quarter)
    coarsened_work = coarsen_text("Released on 2025-03-14.", compartment="work")
    assert "2025-03" in coarsened_work
    assert "2025-03-14" not in coarsened_work

    # Neutral technical text has NONE QID risk
    neutral = assess_qid("Use SQLite WAL mode for fast concurrent reads.", compartment="work")
    assert neutral.risk == "NONE"
    assert neutral.tags == ()


def test_session_qid_budget_deduplicates_handles_persists_and_resets(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    budget1 = SessionQidBudget(vault)
    # Charging h1 (LOW) and h2 (NONE) -> costs 1 point
    permitted, blocked = budget1.charge_handles(
        [("UNIT-11111111", "LOW"), ("UNIT-22222222", "NONE")],
        max_points=2,
    )
    assert permitted == {"UNIT-11111111", "UNIT-22222222"}
    assert blocked == set()
    assert budget1.points_used == 1

    # Re-charging same handle (e.g. fetch after search) in a fresh instance costs 0 extra points
    budget2 = SessionQidBudget(vault)
    permitted2, blocked2 = budget2.charge_handles(
        [("UNIT-11111111", "LOW"), ("UNIT-33333333", "LOW"), ("UNIT-44444444", "LOW")],
        max_points=2,
    )
    assert "UNIT-11111111" in permitted2
    assert "UNIT-33333333" in permitted2
    assert "UNIT-44444444" in blocked2
    assert budget2.points_used == 2

    # Reset clears session file cleanly
    reset_session_budget(vault)
    budget3 = SessionQidBudget(vault)
    assert budget3.points_used == 0
