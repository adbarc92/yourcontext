# Project Status

## State summary

<!-- repo-state:summary — rewritten by `repo-state wrap`; delete this line to keep a hand-written summary -->

- **Updated:** 2026-12-13
- **Branch:** `main`
- **Focus:** v0.1 public-ready release (Claude, Claude Code, ChatGPT, PDF/DOCX/MD pipeline + offline demo + guided CLI + cross-platform CI)
- **Next steps:**
  - Real-world dogfooding run against a local vault and local LLM server (`ctxvault doctor` / `ctxvault run`)
  - Set real GitHub repository URL in `README.md` and `pyproject.toml` before publishing publicly
  - Optional: publish clean orphan initial commit to public GitHub remote (so old local development commits are not exposed)

## Session log
### 2026-12-13 — Public readiness, ChatGPT adapter, and UX upgrades
- Added `ChatGPTExportAdapter` (tree-mapping branch traversal, coexistence with Anthropic `conversations.json`, logical-ID dedupe, Tier B)
- Added TTY-safe live Rich progress bars across Stages 0–3a, 30-second offline `ctxvault demo`, `ctxvault status` dashboard, and one-command guided `ctxvault run`
- Added MIT `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `docs/architecture.md`, cross-platform public `README.md`, PyPI/packaging metadata, and Linux/macOS/Windows GitHub Actions CI
- Removed internal session handoff/plan docs from tracked files so working tree contains zero personal references
