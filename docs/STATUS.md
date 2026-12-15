# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-15
- **Branch:** `main` (`a62b504`, includes merged `feat/surgical-vault-query` adding `yourcontext query` subcommand + privacy sanitizer; orphan `public-main @ 4d5ff17` preserved; both backed up privately to `adbarc92/yourcontext`)
- **Focus:** `yourcontext` v0.1.0 private backup complete; public launch remains gated on owner review (`handoffs/yourcontext-launch/`). `yourcontext query` surgical vault query subcommand merged on `main`.
- **Next steps:**
  - Owner demo review before any public repository flip (`public-main` stays private until approved)
  - Optional: dogfood the pipeline against a private local exports folder using `--log-only`

## Session log
### 2026-12-15 — Private backup & STATUS reconciliation (`yourcontext query` merged)
- **Branch:** `main` (`a62b504`, `feat/surgical-vault-query` merged) + `public-main` (`4d5ff17`) · **Remote:** private `adbarc92/yourcontext` created after secret/vault-leak audit.
- **Progress:** Reconciled `STATUS.md` with the 2026-12-14 `yourcontext query` merge (`a62b504`), created private GitHub backup `adbarc92/yourcontext`, and pushed `main` + `public-main` (strictly private; public flip stays gated on owner).
### 2026-12-14 — Finalized project name (`yourcontext`), browser UI verification, and orphan release prep
- **Branch:** `main` (`feat/rename-yourcontext` merged) + `public-main` (orphan single-commit release branch) · **Tests:** 87 passing (`ruff`, `mypy --strict`, `node --check`, privacy/naming readiness oracle, and `yourcontext demo` clean)
- **Progress:** Vetted ownership-focused names across PyPI, GitHub, and web search; owner selected `yourcontext` targeting `https://github.com/adbarc92/yourcontext` (recorded in `docs/decisions/0002-project-name-yourcontext.md`). Renamed `src/ctxvault/` → `src/yourcontext/`, CLI, `.yourcontext/`, `yourcontext-vault`, UI headers/tokens, URLs, tests, and `uv.lock`. Verified all 5 Focused Stepper steps and Review & Resolve live in a browser (`17/17` HTTP 200, zero console errors) and fixed the Step 3 setup-guide button-label mismatch (`Scan for Local AI` → `Check if Local AI is running`). Renamed local repo directory to `yourcontext` and cut clean orphan branch `public-main`.
- **Next:** Optional `--log-only` dogfood pass, then push `public-main` to `github.com/adbarc92/yourcontext` and tag `v0.1.0`.

### 2026-12-13 — Focused Stepper UI redesign + leak-safe `--log-only` CLI mode
- **Branch:** `main` · **Tests:** 87 passing (`ruff`, `mypy`, `node --check`, and privacy scans clean)
- **Progress:** Added leak-safe `--log-only` CLI mode (`logging_utils.py`, `cli.py`, `tests/test_log_only.py`, `6e52a77`). Replaced stacked-card UI in `ui_assets/index.html` with the owner-selected Focused Stepper skin (5 single-task steps, zero emojis, zero CDNs, `textContent`-only DOM, full API parity).
- **Next:** Run `--log-only` dogfooding on real exports, spot-check UI, and finalize public launch URLs.

### 2026-12-13 — Local LLM setup guides and visual Review & Conflict Resolver
- Recorded ADR `docs/decisions/0001-local-browser-ui-and-llm-setup-guides.md` (`6fd6d13`)
- Added `llm_guides.py`, `docs/llm-setup.md`, `guides llm|lmstudio|ollama`, `review_api.py`, Step 3 Local AI setup cards, and the visual `Review & Resolve` workflow
