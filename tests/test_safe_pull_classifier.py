"""Frozen Red-first tests for 4-facet deterministic SafePull classifier."""

from __future__ import annotations

from yourcontext.safe_pull.classifier import (
    LOCKED_COMPARTMENTS,
    classify_atom,
    classify_document_atoms,
)

from yourcontext.safe_pull.atomizer import RawAtom, atomize_unit_text
from yourcontext.safe_pull.config import ClassificationConfig, SafePullPolicy


def test_secret_tainted_is_per_atom_only_not_whole_doc() -> None:
    policy = SafePullPolicy()
    body = (
        "We use SQLite FTS5 for local architecture indexing.\n\n"
        "OPENAI_API_KEY=sk-proj-abc123456789012345678901234567890\n\n"
        "The goal is to keep search latency under 50ms.\n"
    )
    atoms = atomize_unit_text(body)
    results = classify_document_atoms(
        atoms,
        doc_text=body,
        doc_title="Architecture notes",
        relpath="10_archive/anthropic-chats/arch.md",
        layer="archive",
        policy=policy,
    )
    assert len(results) == len(atoms)
    by_text = {a.text: c for a, c in zip(atoms, results, strict=True)}

    secret_cls = [c for t, c in by_text.items() if "sk-proj-" in t]
    assert len(secret_cls) == 1
    assert secret_cls[0].domain_compartment == "secret_tainted"

    clean_cls = [c for t, c in by_text.items() if "50ms" in t]
    assert len(clean_cls) == 1
    assert clean_cls[0].domain_compartment == "work"
    assert clean_cls[0].epistemic_role == "goal"
    assert clean_cls[0].psych_shield == "NONE"


def test_doc_level_sensitive_prior_escalates_work_atoms_but_preserves_clean_goal_psych_shield() -> (
    None
):
    policy = SafePullPolicy()
    body = (
        "After talking with my doctor about my blood pressure and prescription dosage, "
        "I realized I need better balance.\n\n"
        "My goal by Q2 is to finish the local CLI tool and keep weekly hours under 35.\n"
    )
    atoms = atomize_unit_text(body)
    results = classify_document_atoms(
        atoms,
        doc_text=body,
        doc_title="Clinic follow-up and health planning",
        relpath="10_archive/anthropic-chats/clinic-chat.md",
        layer="archive",
        policy=policy,
    )
    goal_pairs = [(a, c) for a, c in zip(atoms, results, strict=True) if "Q2" in a.text]
    assert len(goal_pairs) == 1
    _, goal_cls = goal_pairs[0]
    # Document sensitivity prior escalates to health (never exposed by search_work)
    assert goal_cls.domain_compartment == "health"
    assert goal_cls.domain_compartment in LOCKED_COMPARTMENTS
    # Epistemic role and per-atom psych_shield remain clean so search_facet can extract the goal
    assert goal_cls.epistemic_role == "goal"
    assert goal_cls.psych_shield == "NONE"


def test_mixed_paragraph_separates_goal_from_psychological_vulnerability() -> None:
    policy = SafePullPolicy()
    body = (
        "My goal for Q1 is to ship the minimal open-source release with zero paid dependencies. "
        "I keep spiraling with imposter syndrome and self-sabotage whenever I think about "
        "launching and my therapist said it connects to childhood shame.\n"
    )
    atoms = atomize_unit_text(body)
    results = classify_document_atoms(
        atoms,
        doc_text=body,
        doc_title="Launch reflection",
        relpath="10_archive/anthropic-chats/reflect.md",
        layer="archive",
        policy=policy,
    )
    goal_cls = [c for a, c in zip(atoms, results, strict=True) if "Q1" in a.text]
    psych_cls = [c for a, c in zip(atoms, results, strict=True) if "imposter syndrome" in a.text]

    assert len(goal_cls) == 1
    assert len(psych_cls) == 1
    assert goal_cls[0].epistemic_role == "goal"
    assert goal_cls[0].psych_shield == "NONE"
    assert psych_cls[0].psych_shield == "BLOCKED"


def test_sibling_psych_escalates_neutral_clause_without_positive_epistemic_signal() -> None:
    policy = SafePullPolicy()
    atoms = [
        RawAtom(
            atom_idx=0,
            text="I sat in my car for an hour afterwards staring at the rain.",
            heading="",
            has_code=False,
            has_table=False,
            is_claim=False,
            claim_kind=None,
            paragraph_group=0,
        ),
        RawAtom(
            atom_idx=1,
            text="My burnout and panic attacks have been getting worse lately.",
            heading="",
            has_code=False,
            has_table=False,
            is_claim=False,
            claim_kind=None,
            paragraph_group=0,
        ),
    ]
    results = classify_document_atoms(
        atoms,
        doc_text=" ".join(a.text for a in atoms),
        doc_title="Evening note",
        relpath="10_archive/anthropic-chats/evening.md",
        layer="archive",
        policy=policy,
    )
    assert results[1].psych_shield == "BLOCKED"
    assert results[0].psych_shield in ("ELEVATED", "BLOCKED")


def test_folder_overrides_and_hard_block_globs_take_precedence() -> None:
    policy = SafePullPolicy(
        classification=ClassificationConfig(
            hard_block_globs=["10_archive/documents/taxes-*"],
            folder_overrides={"10_archive/obsidian/journal/**": "personal"},
            extra_psych_terms=["rumination loop"],
            extra_deny_terms=["vault-master-passphrase"],
        )
    )
    hard = classify_atom(
        "We chose SQLite for local caching.",
        relpath="10_archive/documents/taxes-2025.md",
        layer="archive",
        policy=policy,
    )
    assert hard.domain_compartment == "secret_tainted"

    deny = classify_atom(
        "Remember vault-master-passphrase for backup.",
        relpath="20_context/topics/ops.md",
        layer="context",
        policy=policy,
    )
    assert deny.domain_compartment == "secret_tainted"

    journal = classify_atom(
        "We decided to refactor the API endpoint.",
        relpath="10_archive/obsidian/journal/2026-01.md",
        layer="archive",
        policy=policy,
    )
    assert journal.domain_compartment == "personal"

    extra_psych = classify_atom(
        "Caught in another rumination loop all afternoon.",
        relpath="20_context/topics/notes.md",
        layer="context",
        policy=policy,
    )
    assert extra_psych.psych_shield == "BLOCKED"


def test_epistemic_roles_and_claim_kind_mapping() -> None:
    policy = SafePullPolicy()
    assert (
        classify_atom(
            "My goal is to reach 1,000 weekly active users by Q3.",
            relpath="20_context/topics/roadmap.md",
            layer="context",
            policy=policy,
        ).epistemic_role
        == "goal"
    )
    assert (
        classify_atom(
            "We decided to choose PostgreSQL over MongoDB for ACID guarantees.",
            relpath="20_context/topics/db.md",
            layer="context",
            policy=policy,
        ).epistemic_role
        == "decision"
    )
    assert (
        classify_atom(
            "Hard limit: must not add any cloud API runtime dependencies.",
            relpath="20_context/topics/rules.md",
            layer="context",
            policy=policy,
        ).epistemic_role
        == "constraint"
    )
    assert (
        classify_atom(
            "I prefer terse bullet tables over long prose.",
            relpath="20_context/topics/style.md",
            layer="context",
            policy=policy,
        ).epistemic_role
        == "preference"
    )
    assert (
        classify_atom(
            "Idea: what if we build a local browser extension for highlights?",
            relpath="20_context/topics/ideas.md",
            layer="context",
            policy=policy,
        ).epistemic_role
        == "idea"
    )
    # Claim kind seeding
    assert (
        classify_atom(
            "Keep outputs under 5 KB.",
            relpath=".yourcontext/claims.jsonl",
            layer="claims",
            policy=policy,
            claim_kind="rule",
        ).epistemic_role
        == "constraint"
    )


def test_ambiguous_prose_fails_closed_to_unclassified() -> None:
    policy = SafePullPolicy()
    cls = classify_atom(
        "The weather turned gray around noon and we walked down the avenue.",
        relpath="10_archive/anthropic-chats/misc.md",
        layer="archive",
        policy=policy,
    )
    assert cls.domain_compartment == "unclassified"
    assert cls.domain_compartment in LOCKED_COMPARTMENTS
