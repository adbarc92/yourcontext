# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-13
- **Branch:** `main`
- **Focus:** v0.1 public-ready release — full Stage 0–4 pipeline (Claude, Claude Code, ChatGPT, Google Gemini Takeout, PDF/DOCX/MD), local `127.0.0.1` browser UI with Local AI setup cards & visual Review/Conflict Resolver, interactive wizard, and cross-platform CI
- **Next steps:**
  - Real-world dogfooding run against a private local vault (`ctxvault ui`, `ctxvault doctor`, or `ctxvault run`)
  - Replace placeholder GitHub URL (`https://github.com/ctxvault/ctxvault`) in `README.md` and `pyproject.toml` before publishing publicly
  - Optional: publish clean orphan initial commit to public GitHub remote (so pre-scrub local commits are not exposed)

## Session log
### 2026-12-13 — Local LLM setup guides and visual Review & Conflict Resolver
- Recorded ADR `docs/decisions/0001-local-browser-ui-and-llm-setup-guides.md`
- Added `src/ctxvault/llm_guides.py`, `docs/llm-setup.md`, `ctxvault guides llm|lmstudio|ollama`, and wizard inline Local AI setup offer
- Added `src/ctxvault/review_api.py`, `/api/llm-guides` + `/api/review/*` endpoints in `src/ctxvault/ui.py`, Step 3 Local AI setup cards, and the visual `Review & Resolve` tab in `src/ctxvault/ui_assets/index.html`

### 2026-12-13 — Non-technical UX, local browser UI, and Gemini Takeout support
- Added `GeminiTakeoutAdapter`, provider export guides (`docs/export-guides.md`), native OS folder picker with cloud-sync warnings, loopback local LLM auto-detector, `ctxvault ui`, and `ctxvault start`
