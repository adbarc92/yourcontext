# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-14
- **Branch:** `main` (clean orphan release branch `public-main` ready for v0.1.0 launch; 87 tests passing, `ruff` + `mypy --strict` + `node --check` + browser UI check clean)
- **Focus:** `yourcontext` v0.1.0 public launch ready — renamed from working name `ctxvault` across package, CLI, `.yourcontext/`, UI, docs, and tests; GitHub URLs finalized to `https://github.com/adbarc92/yourcontext`; live browser sanity-check passed across all 5 Focused Stepper steps and Review & Resolve
- **Next steps:**
  - Optional: dogfood the pipeline against a private local exports folder using `--log-only` (keeping all detailed output strictly in `<vault>/.yourcontext/logs/`)
  - Create the public GitHub repository `adbarc92/yourcontext`, push `public-main` as `main`, and tag `v0.1.0`

## Session log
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
