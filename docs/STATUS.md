# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-13
- **Branch:** `main` (`6e52a77`, 87 tests passing, `ruff` + `mypy --strict` clean)
- **Focus:** v0.1 public-ready release — full Stage 0–4 pipeline (Claude, Claude Code, ChatGPT, Google Gemini Takeout, PDF/DOCX/MD), leak-safe `--log-only` CLI mode, local `127.0.0.1` browser UI with Local AI setup cards & visual Review/Conflict Resolver, interactive wizard, and cross-platform CI
- **Next steps:**
  - Pick a winning UI skin (or hybrid) from the 4-variant prototype (A Swiss Archival / B Desktop Native / C Focused Stepper / D Obsidian Studio) and promote it into `src/ctxvault/ui_assets/index.html`
  - Dogfood the pipeline against a private local exports folder using `--log-only` (keeping all detailed output strictly in `<vault>/.ctxvault/logs/`)
  - Replace placeholder GitHub URL (`https://github.com/ctxvault/ctxvault`) in `README.md` and `pyproject.toml`, then publish clean orphan initial commit before social launch

## Session log
### 2026-12-13 — Leak-safe `--log-only` CLI mode and 4-skin UI prototype
- **Branch:** `main` (`6e52a77`) · **Tests:** 87 passing (`ruff` + `mypy` clean, zero privacy leaks)
- **Progress:** Added `src/ctxvault/logging_utils.py`, global + per-command `--log-only` across all pipeline commands in `src/ctxvault/cli.py`, and canary leak tests in `tests/test_log_only.py`. Built throwaway 4-skin UI prototype (A/B/C/D) for non-slop UI redesign review.
- **Next:** Choose UI skin to ship into `src/ctxvault/ui_assets/index.html`, run `--log-only` dogfooding on real vault, and finalize public launch URLs.

### 2026-12-13 — Local LLM setup guides and visual Review & Conflict Resolver
- Recorded ADR `docs/decisions/0001-local-browser-ui-and-llm-setup-guides.md` (`6fd6d13`)
- Added `src/ctxvault/llm_guides.py`, `docs/llm-setup.md`, `ctxvault guides llm|lmstudio|ollama`, `src/ctxvault/review_api.py`, Step 3 Local AI setup cards, and the visual `Review & Resolve` tab in `src/ctxvault/ui_assets/index.html`

### 2026-12-13 — Non-technical UX, local browser UI, and Gemini Takeout support
- Added `GeminiTakeoutAdapter`, provider export guides (`docs/export-guides.md`), native OS folder picker with cloud-sync warnings, loopback local LLM auto-detector, `ctxvault ui`, and `ctxvault start` (`9f2bc9d`)
