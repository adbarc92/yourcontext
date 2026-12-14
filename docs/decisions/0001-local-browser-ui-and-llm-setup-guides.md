---
type: adr
status: decided
updated: 2026-12-13
---

# Keep the 127.0.0.1 local browser UI and add Local LLM setup guides + visual Review/Conflict Resolver

## Current state
Status: decided 2026-12-13; implementation in progress.
**Decision:** Keep the lightweight loopback-only (`127.0.0.1`) browser UI (`ctxvault ui`) instead of building a packaged Electron/Tauri desktop app for v0.1, and upgrade it with (1) non-technical Local LLM setup guides (LM Studio / Ollama / llama-server + model recommendations) across `ctxvault ui`, `ctxvault start`, `ctxvault guides llm`, and `docs/llm-setup.md`, and (2) a visual Conflict & Review Resolver tab inside `ctxvault ui` so users never have to hand-edit `resolutions.yaml` or `aliases.yaml`.
**Open questions:** Standalone packaged installer (`.exe`/`.dmg`) deferred until post-release user demand justifies code-signing overhead (raised 2026-12-13).

## History
### 2026-12-13 — options: UI packaging strategy and scope of top-level LLM instructions
- Who: agent proposed options; owner decided.
- What: Two design questions were put to the owner:
  1. Which "top-level LLM instructions" to add:
     - Option A (recommended): Non-tech Local LLM setup guide (LM Studio / Ollama install + model picker right inside `ctxvault ui`, wizard & docs)
     - Option B: User-authored top-level instructions box saved to `20_context/manual/`
     - Option C: Repo-level `AGENTS.md` / `CLAUDE.md`
  2. How far to take the UI right now:
     - Option A (recommended): Keep and polish the `127.0.0.1` browser UI (add visual Conflict/Review resolver tab + Local LLM setup cards)
     - Option B: Keep `ctxvault ui` minimal for now
     - Option C: Build a standalone packaged desktop app (Tauri / PyInstaller double-click bundle)
- Evidence: Owner selected "(Recommended) Non-tech Local LLM setup guide (LM Studio / Ollama install + model picker right inside ctxvault ui, wizard & docs)" and "(Recommended) Keep and polish the 127.0.0.1 browser UI (add visual Conflict/Review resolver tab + Local LLM setup cards)".
