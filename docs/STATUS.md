# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-19
- **Branch:** `fix/blitz7-codex-w4-backport` (Codex Wave 4 backport PR into `dev/main` @ `86413ca`). Two remotes with **unrelated orphan histories**:
  - `origin` = `adbarc92/yourcontext` — **PUBLIC**. Holds the `v0.1.0` orphan release (`4d5ff17`) + Codex Wave 4 fix PR #2 (`31358aa`). Public audit found zero personal paths, zero vault leaks, zero `ctxvault` refs, and zero "local skills repository" refs.
  - `dev` = `adbarc92/yourcontext-dev` — **PRIVATE**. Holds `yourcontext query` (`a62b504`, `1b42bdd`, `86413ca`) plus this Wave 4 backport PR (`fix/blitz7-codex-w4-backport`).
- **Focus:** Bring `dev` to parity with the public Wave 4 safety/edge-case fixes (`31358aa`) so the frozen Red tests in `tests/test_codex_edge_cases.py` pass.
- **Next steps:**
  - Verified on this PR: `195 passed`, `ruff check .` clean, `mypy src tests` clean (`72 source files`), `yourcontext demo` exit `0`
  - Do NOT overwrite `origin/main` with `dev/main` history (unrelated orphan split)
  - Shipping `yourcontext query` to `adbarc92/yourcontext` requires re-cutting orphan `public-main` from `dev/main`, only on owner approval

## Session log
### 2026-12-19 — Codex Wave 4 backport into `dev` + remote split reconciliation
- **Branch:** `fix/blitz7-codex-w4-backport` (off `dev/main` @ `86413ca`) · **Tests:** `195 passed` (`ruff`, `mypy --strict`, `yourcontext demo` clean)
- **Progress:** Backported the 6 public `31358aa` fixes into `src/yourcontext/` (no `tests/` edits): `ijson.items(..., use_float=True)` so fractional Unix timestamps normalize (`adapters/anthropic.py`); final JSONL record without trailing LF is parsed in `is_claude_code_jsonl_stream` (`adapters/claude_code.py`); `_compact_claims_file` (`extract.py`) and `_load_claims` (`synthesize.py`) iterate the file handle instead of `splitlines()` so U+2028/U+2029 inside JSON strings no longer split records; `emit_safe_metrics` uses an explicit `_STRING_METRIC_ALLOWLIST` (`raw_mode` in `RawMode`, `error_type` identifier regex; any other string key dropped) (`logging_utils.py`); `run_tier` refreshes `archive_relpath` for renamed archive files via `upsert_archive_doc` (`tier.py`).
- **Remotes:** Recorded that `origin` (`adbarc92/yourcontext`) is already PUBLIC and `dev` (`adbarc92/yourcontext-dev`) is PRIVATE; this supersedes the 2026-12-15 "private backup" wording below.
- **Next:** Merge after the suite is verified; re-cut orphan `public-main` for `yourcontext query` only on owner approval.

### 2026-12-15 — Private backup & STATUS reconciliation (`yourcontext query` merged)
- **Branch:** `main` (`a62b504`, `feat/surgical-vault-query` merged) + `public-main` (`4d5ff17`) · **Remote:** private `adbarc92/yourcontext` created after secret/vault-leak audit.
- **Progress:** Reconciled `STATUS.md` with the 2026-12-14 `yourcontext query` merge (`a62b504`), created private GitHub backup `adbarc92/yourcontext`, and pushed `main` + `public-main` (strictly private; public flip stays gated on owner).

### 2026-12-14 — Finalized project name (`yourcontext`), browser UI verification, and orphan release prep
- **Branch:** `main` (`feat/rename-yourcontext` merged) + `public-main` (orphan single-commit release branch) · **Tests:** 87 passing (`ruff`, `mypy --strict`, `node --check`, privacy/naming readiness oracle, and `yourcontext demo` clean)
- **Progress:** Vetted ownership-focused names across PyPI, GitHub, and web search; owner selected `yourcontext` targeting `https://github.com/adbarc92/yourcontext` (recorded in `docs/decisions/0002-project-name-yourcontext.md`). Renamed `src/ctxvault/` → `src/yourcontext/`, CLI, `.yourcontext/`, `yourcontext-vault`, UI headers/tokens, URLs, tests, and `uv.lock`. Verified all 5 Focused Stepper steps and Review & Resolve live in a browser (`17/17` HTTP 200, zero console errors) and fixed the Step 3 setup-guide button-label mismatch (`Scan for Local AI` → `Check if Local AI is running`). Renamed local repo directory to `yourcontext` and cut clean orphan branch `public-main`.
- **Next:** Optional `--log-only` dogfood pass, then push `public-main` to `github.com/adbarc92/yourcontext` and tag `v0.1.0`.
