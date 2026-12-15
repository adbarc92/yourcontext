"""Frozen oracle tests for visual Conflict/Review Resolver API and Local LLM cards in UI."""

from __future__ import annotations

from pathlib import Path

import httpx
import yaml

from yourcontext.models import Claim
from yourcontext.review_api import (
    accept_alias,
    load_review_state,
    promote_claim,
    reject_claim,
    resolve_conflict,
)
from yourcontext.synthesize import run_synthesize
from yourcontext.ui import LocalUiServer
from yourcontext.vault import init_vault


def _make_claim(
    cid: str,
    *,
    subject: str,
    subject_kind: str,
    kind: str,
    statement: str,
    entities: list[str] | None = None,
    confidence: float = 0.9,
) -> Claim:
    return Claim(
        id=cid,
        doc_id="doc_rev",
        chunk_idx=0,
        source_archive="10_archive/claude-code/doc_rev.md",
        subject=subject,
        subject_kind=subject_kind,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        statement=statement,
        entities=entities or [],
        confidence=confidence,
        valid_from=None,
        replaces_previous=False,
        evidence_quote=statement,
        extracted_at="2026-12-13T00:00:00Z",
        model_id="qwen3-14b",
        prompt_version="ext_test",
    )


def _seed_review_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "review_vault"
    paths = init_vault(vault, use_git=False)
    claims = [
        _make_claim(
            "clm_c1",
            subject="Formatting",
            subject_kind="preferences",
            kind="rule",
            statement="Always use verbose responses.",
            entities=["Formatting"],
            confidence=0.9,
        ),
        _make_claim(
            "clm_c2",
            subject="Formatting",
            subject_kind="preferences",
            kind="rule",
            statement="Never use verbose responses; stay concise.",
            entities=["Formatting"],
            confidence=0.85,
        ),
        _make_claim(
            "clm_low_keep",
            subject="Notes",
            subject_kind="topic",
            kind="topic_note",
            statement="Prefer plain Markdown files.",
            entities=["Plain Markdown", "plain-markdown"],
            confidence=0.4,
        ),
        _make_claim(
            "clm_low_drop",
            subject="Notes",
            subject_kind="topic",
            kind="topic_note",
            statement="One-off throwaway test fact.",
            confidence=0.3,
        ),
    ]
    paths.claims_path.write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\n", encoding="utf-8"
    )
    run_synthesize(vault, allow_dirty=True, use_llm=False)
    return vault


def test_review_api_load_resolve_promote_reject_and_alias(tmp_path: Path) -> None:
    vault = _seed_review_vault(tmp_path)
    state = load_review_state(vault)
    assert len(state["conflicts"]) == 1
    assert len(state["low_confidence"]) == 2
    assert len(state["alias_suggestions"]) >= 1

    conflict_id = str(state["conflicts"][0]["id"])
    resolve_conflict(vault, conflict_id=conflict_id, winner_claim_ids=["clm_c2"], note="Concise")
    promote_claim(vault, claim_id="clm_low_keep")
    reject_claim(vault, claim_id="clm_low_drop", reason="Not durable")
    accept_alias(vault, canonical="Plain Markdown", aliases=["plain-markdown"])

    res_yaml = yaml.safe_load((vault / "20_context" / "resolutions.yaml").read_text("utf-8"))
    assert res_yaml["conflicts"][conflict_id]["status"] == "resolved"
    assert "clm_c2" in res_yaml["conflicts"][conflict_id]["winner_claim_ids"]

    aliases_yaml = yaml.safe_load((vault / "20_context" / "aliases.yaml").read_text("utf-8"))
    assert "Plain Markdown" in aliases_yaml["entities"]
    assert "plain-markdown" in aliases_yaml["entities"]["Plain Markdown"]


def test_local_ui_llm_guides_and_visual_review_endpoints(tmp_path: Path) -> None:
    vault = _seed_review_vault(tmp_path)

    with LocalUiServer(port=0) as srv:
        headers = {"X-YourContext-Token": srv.auth_token}
        with httpx.Client(base_url=srv.url, trust_env=False, timeout=10.0) as client:
            # 1. Index HTML includes Local AI setup section and Review & Resolve UI
            home = client.get("/")
            assert home.status_code == 200
            lower = home.text.lower()
            assert "review" in lower and "resolve" in lower
            assert "lm studio" in lower or "/api/llm-guides" in lower

            # 2. /api/llm-guides protected by token and returns runners + models
            assert client.get("/api/llm-guides").status_code == 403
            r_llm = client.get("/api/llm-guides", headers=headers)
            assert r_llm.status_code == 200
            llm_data = r_llm.json()
            assert {g["id"] for g in llm_data["guides"]} >= {"lmstudio", "ollama", "llama_server"}
            assert len(llm_data["models"]) >= 3

            # 3. /api/review returns structured conflicts, low_confidence, alias_suggestions
            r_rev = client.get("/api/review", headers=headers, params={"vault": str(vault)})
            assert r_rev.status_code == 200
            rev = r_rev.json()
            assert len(rev["conflicts"]) == 1
            cid = rev["conflicts"][0]["id"]

            # 4. Resolve conflict + promote + reject + alias + apply -> rebuilds 30_exports!
            assert (
                client.post(
                    "/api/review/resolve",
                    headers=headers,
                    json={"vault": str(vault), "conflict_id": cid, "winner_claim_ids": ["clm_c2"]},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/review/promote",
                    headers=headers,
                    json={"vault": str(vault), "claim_id": "clm_low_keep"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/review/reject",
                    headers=headers,
                    json={"vault": str(vault), "claim_id": "clm_low_drop", "reason": "noise"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/review/alias",
                    headers=headers,
                    json={
                        "vault": str(vault),
                        "canonical": "Plain Markdown",
                        "aliases": ["plain-markdown"],
                    },
                ).status_code
                == 200
            )

            r_apply = client.post(
                "/api/review/apply",
                headers=headers,
                json={"vault": str(vault), "no_synth_llm": True},
            )
            assert r_apply.status_code == 200, r_apply.text
            assert r_apply.json()["unresolved_conflicts"] == 0
            assert (vault / "30_exports" / "CLAUDE.md").is_file()
            claude_text = (vault / "30_exports" / "CLAUDE.md").read_text(encoding="utf-8")
            assert "Never use verbose responses; stay concise." in claude_text
            assert "One-off throwaway test fact." not in claude_text
