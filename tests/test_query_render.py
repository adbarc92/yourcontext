"""Tests for privacy sanitizer, dual private/share-safe renderer, and atomic output writer."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from yourcontext.query.render import RenderedQueryOutputs, render_and_write_outputs
from yourcontext.query.sanitize import RedactionCounts, sanitize_text
from yourcontext.query.scanner import QueryUnit, ScannedClaim, ScannedDoc, ScanResult
from yourcontext.query.scoring import MatchedClaim, MatchedDoc, MatchedExcerpt, QueryMatchSet
from yourcontext.query.spec import (
    QueryMatching,
    QueryPrivacy,
    QuerySpec,
    WeightedTerm,
)


def _make_unit(doc_id: str, idx: int, text: str, *, heading: str = "Assistant") -> QueryUnit:
    return QueryUnit(
        unit_id=f"{doc_id}#{idx}",
        doc_id=doc_id,
        layer="archive",
        unit_index=idx,
        speaker="Assistant",
        heading=heading,
        text=text,
        raw_char_count=len(text),
        code_char_count=0,
        has_table=False,
        list_item_count=0,
        has_subheading=False,
    )


def _make_matched_doc(
    idx: int,
    *,
    title: str,
    relpath: str,
    excerpt_text: str,
    source_subdir: str = "anthropic-chats",
    updated_at: str = "2026-10-14T18:22:00Z",
    created_at: str = "2026-10-01T10:00:00Z",
    score: float = 10.0,
) -> MatchedDoc:
    doc_id = f"doc_{idx}"
    unit = _make_unit(doc_id, 0, excerpt_text)
    doc = ScannedDoc(
        doc_id=doc_id,
        logical_id=None,
        layer="archive",
        source_subdir=source_subdir,
        relpath=relpath,
        title=title,
        signal_tier="A",
        created_at=created_at,
        updated_at=updated_at,
        units=[unit],
    )
    excerpt = MatchedExcerpt(
        unit_indices=[0],
        score=score,
        matched_anchors=["youtube"],
        matched_boosters=["niche"],
        matched_penalties=[],
        text=f"#### Assistant\n\n{excerpt_text}",
        trimmed=False,
    )
    return MatchedDoc(
        handle=f"[DOC-{idx:03d}]",
        doc=doc,
        best_score=score,
        matched_terms=["youtube", "niche"],
        excerpts=[excerpt],
    )


def _make_matched_claim(
    idx: int,
    *,
    subject: str = "Channel Strategy",
    statement: str = "Evergreen niches stabilize RPM.",
    source_archive: str = "10_archive/anthropic-chats/secret_roadmap_alice.md",
    timestamp: str = "2026-10-14T09:00:00Z",
    score: float = 7.5,
) -> MatchedClaim:
    claim_id = f"clm_{idx}"
    body = f"[decision] {subject}: {statement}"
    unit = _make_unit(claim_id, 0, body, heading=f"{subject} (decision)")
    claim = ScannedClaim(
        claim_id=claim_id,
        doc_id=f"doc_{idx}",
        source_archive=source_archive,
        subject=subject,
        kind="decision",
        statement=statement,
        evidence_quote="Evidence quote from session.",
        entities=["YouTube"],
        timestamp=timestamp,
        confidence=0.9,
        unit=unit,
    )
    return MatchedClaim(
        handle=f"[CLAIM-{idx:03d}]",
        claim=claim,
        score=score,
        matched_terms=["youtube"],
    )


def _make_spec(
    *,
    slug: str = "youtube-niches",
    keep_dates_grain: str = "month",
    max_share_safe_bytes: int = 49152,
    extra_redact_terms: list[str] | None = None,
) -> QuerySpec:
    return QuerySpec(
        slug=slug,
        intent="Recover YouTube niche ideas",
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
        privacy=QueryPrivacy(
            redact_paths=True,
            scrub_pii=True,
            keep_dates_grain=keep_dates_grain,  # type: ignore[arg-type]
            max_share_safe_bytes=max_share_safe_bytes,
            extra_redact_terms=extra_redact_terms or [],
        ),
    )


def _make_scan(tmp_path: Path, docs: list[MatchedDoc], claims: list[MatchedClaim]) -> ScanResult:
    return ScanResult(
        vault_root=tmp_path / "vault",
        meta_dir_name=".yourcontext",
        docs=[m.doc for m in docs],
        claims=[c.claim for c in claims],
        docs_scanned=len(docs) + 3,
        units_scanned=24,
        claims_scanned=len(claims) + 1,
        malformed_claims_skipped=0,
        logical_dupes_collapsed=1,
    )


def test_sanitize_text_redacts_paths_pii_secrets_queries_and_custom_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("yourcontext.query.sanitize.getpass.getuser", lambda: "bobowner")
    privacy = QueryPrivacy(
        redact_paths=True,
        scrub_pii=True,
        extra_redact_terms=["AcmeCorp", "path"],
    )
    raw = "\n".join(
        [
            r"Win backslash: E:\FixtureVault\secret.md and UNC \\fileserver\share\notes.txt",
            "Win forward: C:/Users/alice/file.txt and POSIX /Users/alice/foo and /home/bob/bar",
            "Emails: alice@example.com and bob.smith+work@acme.co.uk",
            "Phones: (555) 123-4567 and 555-867-5309 and +1-800-555-0199",
            "OpenAI sk-1234567890abcdef1234 and Anthropic sk-ant-api03-abcdef1234567890",
            "GitHub ghp_1234567890abcdefghij123456 gho_1234567890abcdefghij123456",
            "GH PAT github_pat_1234567890abcdefghij12",
            "Google AIzaSyDummyKey123456789012345 Slack xoxb-1234567890-abcdef1234 "
            "AWS AKIAIOSFODNN7EXAMPLE",
            "JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123456789",
            "Auth header: Bearer mySecretTokenValue1234567890",
            "URL clean https://example.com/docs/guide and URL query "
            "https://example.com/cb?token=AIzaSySecondKey1234567890123&next=home",
            "Users: alice, bobowner, [USER], and short id al",
            "Custom: Working with AcmeCorp on task-management-system-demo.",
        ]
    )

    scrubbed, counts = sanitize_text(raw, privacy, extra_usernames=("alice", "al", "user"))

    assert r"E:\FixtureVault" not in scrubbed
    assert "fileserver" not in scrubbed
    assert "C:/Users" not in scrubbed
    assert "/Users/alice" not in scrubbed
    assert "/home/bob" not in scrubbed
    assert "alice@example.com" not in scrubbed
    assert "bob.smith+work@acme.co.uk" not in scrubbed
    assert "555-867-5309" not in scrubbed
    assert "(555) 123-4567" not in scrubbed
    assert "800-555-0199" not in scrubbed
    assert "sk-123456" not in scrubbed
    assert "sk-ant-" not in scrubbed
    assert "ghp_" not in scrubbed
    assert "gho_" not in scrubbed
    assert "github_pat_" not in scrubbed
    assert "AIzaSy" not in scrubbed
    assert "xoxb-" not in scrubbed
    assert "AKIAIOSFODNN7EXAMPLE" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed
    assert "mySecretTokenValue" not in scrubbed
    assert "next=home" not in scrubbed
    assert "https://example.com/docs/guide" in scrubbed
    assert "https://example.com/cb?[REDACTED_QUERY]" in scrubbed
    assert "Bearer [REDACTED_SECRET]" in scrubbed
    assert "task-management-system-demo" in scrubbed
    assert "alice" not in scrubbed.lower()
    assert "bobowner" not in scrubbed.lower()
    assert "acmecorp" not in scrubbed.lower()
    assert "[[USER]]" not in scrubbed
    assert "[REDACTED_PATH]" in scrubbed
    assert "[REDACTED_[REDACTED_TERM]]" not in scrubbed
    assert "short id al" in scrubbed

    assert counts.paths == 5
    assert counts.emails == 2
    assert counts.phones == 3
    assert counts.secrets == 11
    assert counts.url_queries == 1
    assert counts.usernames == 2
    assert counts.extra_terms == 1
    assert counts.total() == 25
    assert counts.as_dict()["secrets"] == 11

    combined = counts + RedactionCounts(paths=2, emails=1)
    assert combined.paths == 7
    assert combined.emails == 3
    assert combined.total() == 28


def test_dual_output_hides_paths_and_titles_in_share_safe_and_manifest(tmp_path: Path) -> None:
    secret_title = "Project Nightingale Secret Channel Ideas"
    secret_filename = "secret_roadmap_alice.md"
    secret_relpath = f"10_archive/anthropic-chats/{secret_filename}"
    mdoc = _make_matched_doc(
        1,
        title=secret_title,
        relpath=secret_relpath,
        excerpt_text=(
            "Brainstorm notes stored at E:\\FixtureVault\\notes.md "
            "and contact alice@example.com."
        ),
    )
    mclaim = _make_matched_claim(
        1,
        subject="Nightingale Pivot",
        statement="Contact owner@example.org for channel branding.",
        source_archive=secret_relpath,
    )
    spec = _make_spec(slug="nightingale-ideas", keep_dates_grain="month")
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[mclaim], duplicates_collapsed=2)
    scan = _make_scan(tmp_path, [mdoc], [mclaim])
    out_dir = tmp_path / "out"

    outputs = render_and_write_outputs(match_set, scan, spec, out_dir)
    assert isinstance(outputs, RenderedQueryOutputs)
    assert outputs.out_dir == out_dir
    assert outputs.private_md_path == out_dir / "nightingale-ideas.private.md"
    assert outputs.share_safe_md_path == out_dir / "nightingale-ideas.share-safe.md"
    assert outputs.manifest_json_path == out_dir / "nightingale-ideas.manifest.json"
    assert list(out_dir.glob("*.tmp")) == []

    private_text = outputs.private_md_path.read_text(encoding="utf-8")
    share_safe_text = outputs.share_safe_md_path.read_text(encoding="utf-8")
    manifest_raw = outputs.manifest_json_path.read_text(encoding="utf-8")
    manifest = json.loads(manifest_raw)

    assert secret_title in private_text
    assert secret_relpath in private_text
    assert "2026-10-14T18:22:00Z" in private_text
    assert "[CLAIM-001]" in private_text

    assert "[DOC-001]" in share_safe_text
    assert "[CLAIM-001]" in share_safe_text
    assert "Redacted:" in share_safe_text
    assert secret_title not in share_safe_text
    assert secret_filename not in share_safe_text
    assert secret_relpath not in share_safe_text
    assert "alice@example.com" not in share_safe_text
    assert "owner@example.org" not in share_safe_text
    assert r"E:\FixtureVault" not in share_safe_text

    assert secret_title not in manifest_raw
    assert secret_filename not in manifest_raw
    assert secret_relpath not in manifest_raw
    assert "10_archive" not in manifest_raw

    assert manifest["slug"] == "nightingale-ideas"
    assert manifest["docs_scanned"] == scan.docs_scanned
    assert manifest["units_scanned"] == scan.units_scanned
    assert manifest["claims_scanned"] == scan.claims_scanned
    assert manifest["docs_matched"] == 1
    assert manifest["claims_matched"] == 1
    assert manifest["duplicates_collapsed"] == 2
    assert manifest["docs_in_share_safe"] == 1
    assert manifest["docs_omitted_budget"] == 0
    assert manifest["claims_in_share_safe"] == 1
    assert manifest["claims_omitted_budget"] == 0
    assert manifest["local_llm_used"] is False
    assert manifest["local_llm_model"] is None
    assert manifest["redaction_counts"]["paths"] == 1
    assert manifest["redaction_counts"]["emails"] == 2

    assert manifest["documents"] == [
        {
            "handle": "[DOC-001]",
            "layer": "archive",
            "source_subdir": "anthropic-chats",
            "date": "2026-10",
            "score": pytest.approx(10.0),
            "matched_terms": ["youtube", "niche"],
            "excerpt_count": 1,
        }
    ]
    assert manifest["claims"] == [
        {
            "handle": "[CLAIM-001]",
            "kind": "decision",
            "date": "2026-10",
            "score": pytest.approx(7.5),
            "matched_terms": ["youtube"],
        }
    ]


def test_share_safe_scrubs_synthesis_and_prioritizes_cited_docs(tmp_path: Path) -> None:
    docs = [
        _make_matched_doc(
            i,
            title=f"Secret Title {i}",
            relpath=f"10_archive/anthropic-chats/secret_file_{i}.md",
            excerpt_text=(
                f"Idea {i}: detailed YouTube channel niche analysis with structured revenue "
                f"estimates, audience positioning, and production schedule notes. "
                + ("Extra context padding for realistic excerpt sizing. " * 9)
            ),
            score=20.0 - i,
        )
        for i in range(1, 5)
    ]
    spec = _make_spec(slug="budget-test", max_share_safe_bytes=3072)
    match_set = QueryMatchSet(matched_docs=docs, matched_claims=[], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, docs, [])

    synth_rows = "\n".join(
        f"| Niche {i} | High RPM evergreen format referencing [DOC-004] | Medium |"
        for i in range(1, 25)
    )
    synthesis = (
        "Summary citing [DOC-004] with leaked email leak@example.org "
        "and path D:\\Secret\\vault.md.\n\n"
        "| Niche | Notes | Effort |\n"
        "| --- | --- | --- |\n"
        f"{synth_rows}"
    )

    outputs = render_and_write_outputs(
        match_set,
        scan,
        spec,
        tmp_path / "out",
        synthesis_markdown=synthesis,
        local_llm_model="qwen2.5-14b-instruct",
    )

    share_safe_bytes = outputs.share_safe_md_path.read_bytes()
    assert len(share_safe_bytes) == outputs.share_safe_bytes <= 3072
    share_safe_text = share_safe_bytes.decode("utf-8")

    # Synthesis section must be <= 35% of max_share_safe_bytes
    synth_match = re.search(
        r"(## Local LLM Synthesis\n\n.*?)(?=\n\n## Matched Documents|\Z)",
        share_safe_text,
        flags=re.DOTALL,
    )
    assert synth_match is not None
    synth_section = synth_match.group(1)
    assert len(synth_section.encode("utf-8")) <= int(3072 * 0.35)
    assert "[... synthesis trimmed to share-safe budget ...]" in synth_section

    # Leaked email and path in synthesis scrubbed and counted
    assert "leak@example.org" not in share_safe_text
    assert r"D:\Secret\vault.md" not in share_safe_text
    assert outputs.redaction_counts.emails >= 1
    assert outputs.redaction_counts.paths >= 1

    # Cited [DOC-004] is prioritized into share-safe ahead of uncited DOC-002 / DOC-003
    assert "### [DOC-004]" in share_safe_text
    assert outputs.docs_omitted_budget >= 1
    assert "omitted due to byte budget" in share_safe_text
    assert "Secret Title" not in share_safe_text
    assert "secret_file_" not in share_safe_text

    # Private markdown retains uncapped synthesis
    private_text = outputs.private_md_path.read_text(encoding="utf-8")
    assert "Niche 24" in private_text
    assert "qwen2.5-14b-instruct" in private_text


def test_dates_grain_day_month_none(tmp_path: Path) -> None:
    mdoc = _make_matched_doc(
        1,
        title="Date Grain Test",
        relpath="10_archive/anthropic-chats/date_test.md",
        excerpt_text="YouTube niche ideas.",
        updated_at="2026-10-14T18:22:00Z",
    )
    mclaim = _make_matched_claim(1, timestamp="2026-10-14T09:00:00Z")
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[mclaim], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [mdoc], [mclaim])

    out_day = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="day"), tmp_path / "day"
    )
    day_text = out_day.share_safe_md_path.read_text(encoding="utf-8")
    day_manifest = json.loads(out_day.manifest_json_path.read_text(encoding="utf-8"))
    assert "### [DOC-001] · anthropic-chats · 2026-10-14 · score 10.00" in day_text
    assert day_manifest["documents"][0]["date"] == "2026-10-14"
    assert day_manifest["claims"][0]["date"] == "2026-10-14"

    out_month = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="month"), tmp_path / "month"
    )
    month_text = out_month.share_safe_md_path.read_text(encoding="utf-8")
    month_manifest = json.loads(out_month.manifest_json_path.read_text(encoding="utf-8"))
    assert "### [DOC-001] · anthropic-chats · 2026-10 · score 10.00" in month_text
    assert "2026-10-14" not in month_text
    assert month_manifest["documents"][0]["date"] == "2026-10"
    assert month_manifest["claims"][0]["date"] == "2026-10"

    out_none = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="none"), tmp_path / "none"
    )
    none_text = out_none.share_safe_md_path.read_text(encoding="utf-8")
    none_manifest = json.loads(out_none.manifest_json_path.read_text(encoding="utf-8"))
    assert "### [DOC-001] · anthropic-chats · score 10.00" in none_text
    assert "2026-10" not in none_text
    assert none_manifest["documents"][0]["date"] is None
    assert none_manifest["claims"][0]["date"] is None


def test_tiny_byte_budget_and_multibyte_utf8_never_exceeds_limit(tmp_path: Path) -> None:
    mdoc = _make_matched_doc(
        1,
        title="Unicode Test",
        relpath="10_archive/anthropic-chats/unicode.md",
        excerpt_text="Ideas 🚀 — automation 💡 " * 30,
    )
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [mdoc], [])
    spec = _make_spec(max_share_safe_bytes=180)

    outputs = render_and_write_outputs(
        match_set,
        scan,
        spec,
        tmp_path / "tiny",
        synthesis_markdown="Synth 🚀 — table " * 20,
    )
    raw_bytes = outputs.share_safe_md_path.read_bytes()
    assert len(raw_bytes) == outputs.share_safe_bytes <= 180
    raw_bytes.decode("utf-8")


def test_atomic_write_cleans_tmp_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mdoc = _make_matched_doc(
        1,
        title="Atomic Test",
        relpath="10_archive/anthropic-chats/atomic.md",
        excerpt_text="YouTube channel notes.",
    )
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [mdoc], [])
    out_dir = tmp_path / "atomic_out"

    def _boom(self: Path, target: Path) -> Path:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(Path, "replace", _boom)

    with pytest.raises(OSError, match="simulated replace failure"):
        render_and_write_outputs(match_set, scan, _make_spec(), out_dir)

    assert list(out_dir.glob("*.tmp")) == []


def test_exact_budget_boundary_with_claims_and_no_docs(tmp_path: Path) -> None:
    claims = [_make_matched_claim(i, statement=f"Claim statement {i} " * 4) for i in range(1, 6)]
    match_set = QueryMatchSet(matched_docs=[], matched_claims=claims, duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [], claims)

    # Sweep several tight budgets to ensure overflow + headings never overshoot byte cap.
    for limit in (350, 450, 600, 750):
        spec = _make_spec(slug=f"claims-{limit}", max_share_safe_bytes=limit)
        outputs = render_and_write_outputs(match_set, scan, spec, tmp_path / f"b_{limit}")
        on_disk = outputs.share_safe_md_path.read_bytes()
        assert len(on_disk) == outputs.share_safe_bytes <= limit
        assert outputs.claims_in_share_safe + outputs.claims_omitted_budget == len(claims)


def test_sanitize_text_vault_tilde_wsl_spaced_windows_paths_and_idempotency() -> None:
    privacy = QueryPrivacy(redact_paths=True, scrub_pii=True)
    raw = "\n".join(
        [
            "Vault rels: 10_archive/documents/secret.md and 20_context/topics/alpha.md and "
            "00_raw/assets/img.png and 30_exports/CLAUDE.md and 90_review/out.md and "
            ".yourcontext/config.toml and .ctxvault/claims.jsonl.",
            "Tilde: ~/secrets/notes.md and ~\\Documents\\plan.md.",
            "WSL: /mnt/c/Users/alice/secret.txt and /mnt/d/work/repo/notes.md.",
            'Quoted win: "C:\\Users\\alice\\OneDrive - Personal\\Proj\\plan.md" and '
            "'C:\\Program Files (x86)\\My App\\config.toml'.",
            "Unquoted spaced win: C:\\Users\\alice\\OneDrive - Personal\\Proj\\plan.md.",
            "Mid-sentence spaced win: Check "
            "C:\\Users\\alice\\OneDrive - Personal\\Proj\\plan.md and "
            "C:\\Program Files (x86)\\My App\\config.toml for details.",
            "Unquoted forward win: D:/My Vault/OneDrive - Personal/notes.md.",
            "Normal prose after path: See C:\\Users\\alice\\plan.md and then write summary.md.",
            "Prose words: Look in 10_archive and .yourcontext later; ~50 items; drive C: is fine.",
            "URL query: https://example.com/cb?token=secret123&next=home.",
        ]
    )

    scrubbed, counts = sanitize_text(raw, privacy)

    for leaked in (
        "10_archive/documents/secret.md",
        "20_context/topics/alpha.md",
        "00_raw/assets/img.png",
        "30_exports/CLAUDE.md",
        "90_review/out.md",
        ".yourcontext/config.toml",
        ".ctxvault/claims.jsonl",
        "~/secrets/notes.md",
        "~\\Documents\\plan.md",
        "/mnt/c/Users",
        "/mnt/d/work",
        "OneDrive",
        "Personal\\Proj\\plan.md",
        "Program Files (x86)",
        "My App",
        "config.toml",
        "My Vault",
        "C:\\Users\\alice\\plan.md",
        "token=secret123",
    ):
        assert leaked not in scrubbed

    assert (
        "Mid-sentence spaced win: Check [REDACTED_PATH] and [REDACTED_PATH] for details."
        in scrubbed
    )
    assert "and then write summary.md." in scrubbed
    assert "Look in 10_archive and .yourcontext later; ~50 items; drive C: is fine." in scrubbed
    assert "https://example.com/cb?[REDACTED_QUERY]" in scrubbed
    assert counts.paths == 18
    assert counts.url_queries == 1

    # M2 idempotency: second pass over already-scrubbed text must emit zero new redactions.
    scrubbed_twice, counts_twice = sanitize_text(scrubbed, privacy)
    assert scrubbed_twice == scrubbed
    assert counts_twice == RedactionCounts()

    # redact_paths=False leaves all 4 path forms intact.
    unredacted, no_path_counts = sanitize_text(
        raw, QueryPrivacy(redact_paths=False, scrub_pii=True)
    )
    assert "10_archive/documents/secret.md" in unredacted
    assert "~/secrets/notes.md" in unredacted
    assert "/mnt/c/Users/alice/secret.txt" in unredacted
    assert "OneDrive - Personal" in unredacted
    assert no_path_counts.paths == 0


def test_sanitize_text_redacts_unix_and_macos_roots_but_keeps_url_paths() -> None:
    privacy = QueryPrivacy(redact_paths=True, scrub_pii=True)
    unix_paths = (
        "/tmp/secret.txt",
        "/var/log/vault.log",
        "/Volumes/MyDrive/notes.md",
        "/private/tmp/export.zip",
        "/etc/hosts",
        "/opt/local/secret.md",
        "/srv/data/dump.sql",
        "/root/.bashrc",
        "/media/usb/backup.tar",
        "/run/user/1000/socket",
    )
    raw = "\n".join(
        [
            *(f"Bare: see {p} now." for p in unix_paths),
            'Quoted: "/tmp/quoted-file.txt" and `/var/lib/app/state.db`.',
            "Parenthesized: (/opt/vault/data.md).",
            "URL tmp: https://example.com/tmp/page and http://docs.example.org/var/guide.",
            "URL query: https://example.org/var/status?token=secret&next=home.",
            "URL port: https://example.com:8443/opt/download?token=abc and "
            "IPv6 http://[::1]/etc/status.",
            "Markdown link: [guide](https://example.com/Volumes/index.html).",
            "Prose: walk/run and and/or and src/tmp/cache stay as-is.",
        ]
    )

    scrubbed, counts = sanitize_text(raw, privacy)

    for path in unix_paths:
        assert path not in scrubbed
    assert scrubbed.count("Bare: see [REDACTED_PATH] now.") == len(unix_paths)
    for leaked in ("quoted-file", "/var/lib", "/opt/vault"):
        assert leaked not in scrubbed
    assert '"[REDACTED_PATH]' in scrubbed
    assert "`[REDACTED_PATH]`" in scrubbed
    assert "(/opt/vault" not in scrubbed

    assert "https://example.com/tmp/page" in scrubbed
    assert "http://docs.example.org/var/guide" in scrubbed
    assert "https://example.org/var/status?[REDACTED_QUERY]" in scrubbed
    assert "token=secret" not in scrubbed
    assert "https://example.com:8443/opt/download?[REDACTED_QUERY]" in scrubbed
    assert "http://[::1]/etc/status" in scrubbed
    assert "(https://example.com/Volumes/index.html)" in scrubbed
    assert "walk/run and and/or and src/tmp/cache stay as-is." in scrubbed

    assert counts.paths == len(unix_paths) + 3
    assert counts.url_queries == 2

    scrubbed_twice, counts_twice = sanitize_text(scrubbed, privacy)
    assert scrubbed_twice == scrubbed
    assert counts_twice == RedactionCounts()


def test_chat_turn_timestamps_coarsened_in_share_safe_but_kept_in_private(
    tmp_path: Path,
) -> None:
    excerpt_body = (
        "#### Human (2026-04-12T11:55:00Z)\n\n"
        "Which YouTube niches stay strong year-round?\n\n"
        "#### Assistant (2026-04-12T12:00:00Z)\n\n"
        "History explainers earn steady RPM.\n\n"
        "```markdown\n"
        "#### Human (2026-04-12T11:55:00Z)\n"
        "```"
    )
    mdoc = _make_matched_doc(
        1,
        title="Chat Timestamp Grain Test",
        relpath="10_archive/anthropic-chats/chat_ts.md",
        excerpt_text="placeholder",
        updated_at="2026-04-12T12:00:00Z",
    )
    mdoc = MatchedDoc(
        handle=mdoc.handle,
        doc=mdoc.doc,
        best_score=mdoc.best_score,
        matched_terms=mdoc.matched_terms,
        excerpts=[
            MatchedExcerpt(
                unit_indices=[0, 1],
                score=10.0,
                matched_anchors=["youtube"],
                matched_boosters=[],
                matched_penalties=[],
                text=excerpt_body,
                trimmed=False,
            )
        ],
    )
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [mdoc], [])

    out_day = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="day"), tmp_path / "day"
    )
    day_safe = out_day.share_safe_md_path.read_text(encoding="utf-8")
    assert "#### Human (2026-04-12)" in day_safe
    assert "#### Assistant (2026-04-12)" in day_safe
    outside_fence_day = day_safe.split("```markdown", 1)[0]
    assert "T11:55:00Z" not in outside_fence_day
    assert "T12:00:00Z" not in outside_fence_day
    assert "```markdown\n#### Human (2026-04-12T11:55:00Z)\n```" in day_safe

    out_month = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="month"), tmp_path / "month"
    )
    month_safe = out_month.share_safe_md_path.read_text(encoding="utf-8")
    assert "#### Human (2026-04)" in month_safe
    assert "#### Assistant (2026-04)" in month_safe
    outside_fence_month = month_safe.split("```markdown", 1)[0]
    assert "2026-04-12T11:55:00Z" not in outside_fence_month
    assert "2026-04-12" not in outside_fence_month

    out_none = render_and_write_outputs(
        match_set, scan, _make_spec(keep_dates_grain="none"), tmp_path / "none"
    )
    none_safe = out_none.share_safe_md_path.read_text(encoding="utf-8")
    assert "#### Human\n" in none_safe
    assert "#### Assistant\n" in none_safe
    outside_fence_none = none_safe.split("```markdown", 1)[0]
    assert "2026-04" not in outside_fence_none
    assert "2026-04-12T11:55:00Z" not in outside_fence_none

    private_text = out_month.private_md_path.read_text(encoding="utf-8")
    assert "#### Human (2026-04-12T11:55:00Z)" in private_text
    assert "#### Assistant (2026-04-12T12:00:00Z)" in private_text


def test_manifest_and_share_safe_scrub_local_llm_model_and_runtime_budget_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mdoc = _make_matched_doc(
        1,
        title="Model Scrub Test",
        relpath="10_archive/anthropic-chats/model_scrub.md",
        excerpt_text="YouTube niche summary.",
    )
    match_set = QueryMatchSet(matched_docs=[mdoc], matched_claims=[], duplicates_collapsed=0)
    scan = _make_scan(tmp_path, [mdoc], [])

    win_model = r"C:\Users\alice\models\qwen3-14b.gguf"
    out_win = render_and_write_outputs(
        match_set,
        scan,
        _make_spec(extra_redact_terms=["alice"]),
        tmp_path / "win_model",
        synthesis_markdown="Summary citing [DOC-001].",
        local_llm_model=win_model,
    )
    priv_win = out_win.private_md_path.read_text(encoding="utf-8")
    safe_win = out_win.share_safe_md_path.read_text(encoding="utf-8")
    man_win_raw = out_win.manifest_json_path.read_text(encoding="utf-8")
    man_win = json.loads(man_win_raw)

    assert win_model in priv_win
    assert win_model not in safe_win
    assert "C:\\Users\\alice" not in man_win_raw
    assert man_win["local_llm_model"] == "qwen3-14b.gguf"

    posix_model = "/home/alice/models/alice-qwen3-14b.gguf"
    out_posix = render_and_write_outputs(
        match_set,
        scan,
        _make_spec(extra_redact_terms=["alice"]),
        tmp_path / "posix_model",
        synthesis_markdown="Summary citing [DOC-001].",
        local_llm_model=posix_model,
    )
    man_posix = json.loads(out_posix.manifest_json_path.read_text(encoding="utf-8"))
    assert man_posix["local_llm_model"] == "[REDACTED_TERM]-qwen3-14b.gguf"

    # M11: budget overshoot raises RuntimeError at runtime (not an assert strippable via -O).
    monkeypatch.setattr("yourcontext.query.render._truncate_utf8_prefix", lambda text, _n: text)
    with pytest.raises(RuntimeError, match="max_share_safe_bytes"):
        render_and_write_outputs(
            match_set,
            scan,
            _make_spec(max_share_safe_bytes=10),
            tmp_path / "overshoot",
        )
