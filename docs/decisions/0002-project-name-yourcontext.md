---
type: adr
status: implemented
updated: 2026-12-14
---

# Name the project `yourcontext` and publish at `github.com/adbarc92/yourcontext`

## Current state
Status: implemented 2026-12-14 on `feat/rename-yourcontext` (merged to `main` and packaged on orphan release branch `public-main`).
**Decision:** Rename the project, Python package, CLI binary, hidden vault directory (`.yourcontext/`), default vault directory (`yourcontext-vault`), and UI token header (`X-YourContext-Token`) from working name `ctxvault` to `yourcontext`, targeting `https://github.com/adbarc92/yourcontext`. Cut a clean orphan release branch for public launch while stopping short of creating/pushing the public GitHub repo until final owner sign-off.
**Open questions:** Public launch timing and whether to publish on PyPI after the initial GitHub push (raised 2026-12-14).

## History
### 2026-12-14 — researched: working name `ctxvault` unavailable on PyPI and GitHub
- Who: agent researched availability across PyPI, GitHub, and web search.
- What: Checked `ctxvault` and candidate names balancing evocative craft with clarity. Found `ctxvault` is already taken on PyPI and at `github.com/ctxvault`, and several ownership-themed candidates (`OpenContext`, `owncontext.co`, `freehold.earth`, `ContextKeep`) already exist in the personal AI context space.
- Evidence: HTTP availability checks against `pypi.org/pypi/<name>/json` and `github.com/<name>` plus web search for competing AI/context projects.

### 2026-12-14 — options: project name selection
- Who: agent proposed vetted available names; owner refined the direction and decided.
- What: After an initial balanced shortlist (`siftvault`, `selfbrief`, `keepbook`, `gleanvault`, `localbrief`, `lorecask`, `stillbook`, `ctxkeep`, `siftmd`), the owner steered toward ownership and freedom, and the agent offered a second vetted shortlist (`librecontext`, `freekeep`, `ownbrief`, `yourcontext`, `homecontext`, `openkeep`, `ownfolio`, `ownledger`, `freebrief`), all free on PyPI, `github.com/adbarc92/<name>`, top-level `github.com/<name>`, and web search.
- Evidence: Owner direction: "I want something that implies that you own the context and it is freely yours. I think Open Context is already an existing protocol, though". Owner selection: "yourcontext".

### 2026-12-14 — decided: repository URL and release-prep scope
- Who: agent proposed options; owner decided.
- What: Two launch-prep choices were put to the owner:
  1. Target GitHub URL:
     - Option A (recommended): `https://github.com/adbarc92/yourcontext` (matches existing repos)
     - Option B: `https://github.com/yourcontext/yourcontext` (dedicated GitHub org)
  2. Scope for this session:
     - Option A (recommended): Rename package/CLI/docs/folder, run full tests + browser UI check, and prep a clean orphan release branch (stop before pushing publicly)
     - Option B: All of the above, plus create the public GitHub repo and push v0.1.0 now
     - Option C: Rename + run full tests & browser UI check only (keep current git history and folder name)
- Evidence: Owner selected "(Recommended) https://github.com/adbarc92/yourcontext (matches your other repos)" and "(Recommended) Rename package/CLI/docs/folder, run full tests + browser UI check, and prep a clean orphan release branch (stop before pushing publicly)".

### 2026-12-14 — implemented: full rename to `yourcontext`, live browser UI verification, and orphan release prep
- Who: agent executed rename, verified tests and live UI, and prepared clean orphan release branch.
- What: Renamed `src/ctxvault/` to `src/yourcontext/`, updated CLI/dotdir/UI tokens/URLs/docs/tests and `uv.lock`, added stale-name regression guards to `tests/test_public_readiness.py`, verified all 5 Focused Stepper steps and Review & Resolve in a live browser (fixing a Step 3 button-label mismatch in `llm_guides.py`, `ui.py`, and `docs/llm-setup.md`), renamed the local repo folder to `yourcontext`, and cut orphan branch `public-main`.
- Evidence: `ruff check .` (0 errors), `mypy src tests` (0 issues across 59 files), `pytest -v` (87 passed), `node --check` (0), live browser verification at `http://127.0.0.1:18765` (17/17 HTTP 200, 0 console errors).
