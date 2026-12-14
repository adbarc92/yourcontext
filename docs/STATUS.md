# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-13
- **Branch:** `main` (87 tests passing, `ruff` + `mypy --strict` clean)
- **Focus:** v0.1 public-ready release — full Stage 0–4 pipeline (Claude, Claude Code, ChatGPT, Google Gemini Takeout, PDF/DOCX/MD), leak-safe `--log-only` CLI mode, Focused Stepper local `127.0.0.1` browser UI (5-step setup + Local AI setup guides + Review & Resolve), interactive wizard, and cross-platform CI
- **Next steps:**
  - Dogfood the pipeline against a private local exports folder using `--log-only` (keeping all detailed output strictly in `<vault>/.ctxvault/logs/`)
  - Visually sanity-check `ctxvault ui` locally in a browser
  - Replace placeholder GitHub URL (`https://github.com/ctxvault/ctxvault`) in `README.md` and `pyproject.toml`, then publish clean orphan initial commit before social launch

## Session log
### 2026-12-13 — Focused Stepper UI redesign + leak-safe `--log-only` CLI mode
- **Branch:** `main` · **Tests:** 87 passing (`ruff`, `mypy`, `node --check`, and privacy scans clean)
- **Progress:** Added leak-safe `--log-only` CLI mode (`src/ctxvault/logging_utils.py`, `src/ctxvault/cli.py`, `tests/test_log_only.py`, `6e52a77`). Replaced stacked-card UI in `src/ctxvault/ui_assets/index.html` with the owner-selected Focused Stepper skin (5 single-task steps, zero emojis, zero CDNs, `textContent`-only DOM, full API parity).
- **Next:** Run `--log-only` dogfooding on real exports, spot-check `ctxvault ui`, and finalize public launch URLs.

### 2026-12-13 — Local LLM setup guides and visual Review & Conflict Resolver
- Recorded ADR `docs/decisions/0001-local-browser-ui-and-llm-setup-guides.md` (`6fd6d13`)
- Added `src/ctxvault/llm_guides.py`, `docs/llm-setup.md`, `ctxvault guides llm|lmstudio|ollama`, `src/ctxvault/review_api.py`, Step 3 Local AI setup cards, and the visual `Review & Resolve` workflow

### 2026-12-13 — Non-technical UX, local browser UI, and Gemini Takeout support
- Added `GeminiTakeoutAdapter`, provider export guides (`docs/export-guides.md`), native OS folder picker with cloud-sync warnings, loopback local LLM auto-detector, `ctxvault ui`, and `ctxvault start` (`9f2bc9d`)
