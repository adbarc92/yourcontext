# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-13
- **Branch:** `main`
- **Focus:** v0.1 public-ready release with non-technical visual browser UI (`ctxvault ui`), interactive terminal wizard (`ctxvault start`), provider export guides, native OS folder picker, and Claude + Claude Code + ChatGPT + Google Gemini Takeout support
- **Next steps:**
  - Real-world dogfooding run against a local vault and local LLM server (`ctxvault ui`, `ctxvault doctor`, or `ctxvault run`)
  - Set real GitHub repository URL in `README.md` and `pyproject.toml` before publishing publicly
  - Optional: publish clean orphan initial commit to public GitHub remote (so pre-scrub local commits are not exposed)

## Session log
### 2026-12-13 — Non-technical UX, local browser UI, and Gemini Takeout support
- Added `GeminiTakeoutAdapter` (`MyActivity.json` and `MyActivity.html`, cross-format UTC logical-ID dedupe, Tier B)
- Added provider-by-provider export instructions (`src/ctxvault/guides.py`, `docs/export-guides.md`, `ctxvault guides`), native OS folder/file picker (`src/ctxvault/picker.py`) with cloud-sync path warnings, and loopback local LLM auto-detector (`src/ctxvault/detect.py`)
- Added security-hardened loopback-only local browser app (`ctxvault ui`, `127.0.0.1`, per-launch CSRF token, strict CSP, zero external CDNs, live progress polling, safe export preview) and plain-English interactive terminal wizard (`ctxvault start`)

### 2026-12-13 — Public readiness, ChatGPT adapter, and CLI UX upgrades
- Added `ChatGPTExportAdapter`, TTY-safe live Rich progress bars, 30-second offline `ctxvault demo`, `ctxvault status` dashboard, guided `ctxvault run`, MIT `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `docs/architecture.md`, public `README.md`, and cross-platform GitHub Actions CI
