---
name: verify-yourcontext
description: End-to-end offline verification for yourcontext covering lint, strict typing, synthetic P0 repro & SafePull tests, perf ratchets, Atlas v2 checks, and optional local real-vault smoke without leaking private paths.
---

# Verify `yourcontext`

Run every offline verification check before claiming a change in `yourcontext` is complete. Never commit real vault files, local paths, or private personal data into the repository.

## 1. Static Lint & Type Check

```bash
uv run --offline python -m ruff check .
uv run --offline python -m mypy src tests
```

## 2. Full Offline Test Suite (Synthetic P0 Repro, Privacy Firewall, SafePull Layers 1-3, MCP, Public Readiness)

```bash
uv run --offline python -m pytest -v
```

Targeted fast suites during iteration:
- Synthetic P0 repro & firewall: `uv run --offline python -m pytest tests/test_p0_index_and_ingest.py tests/test_p0_query_and_firewall.py tests/test_config_security.py tests/test_ui_hardening.py -q`
- SafePull Layers 1-3 & MCP: `uv run --offline python -m pytest tests/test_safe_pull_core.py tests/test_safe_pull_classifier.py tests/test_safe_pull_engine.py tests/test_safe_pull_subspace_math.py tests/test_safe_pull_distill_unit.py tests/test_safe_pull_layers2_3.py tests/test_mcp_safe_pull.py -q`
- Public hygiene gate: `uv run --offline python -m pytest tests/test_public_readiness.py -q`

## 3. Pipeline Performance Ratchets

```bash
uv run --offline python scripts/bench_pipeline_perf.py
```

Verify every benchmark stays within its ceiling (`safe_pull_search <= 25.0 ms`, `atom_index_sync <= 10000.0 ms`).

## 4. Codebase Atlas v2 Checks

```bash
node .atlas/atlas.mjs map
node .atlas/atlas.mjs lint
node .atlas/atlas.mjs parity
```

## 5. Optional Owner-Local Real-Vault Smoke (Never Committed)

When verifying against a private local vault on the operator's machine, pass the vault path via environment variable or CLI flag at runtime only (never record the path or vault output in git, PR bodies, or committed logs):

```bash
uv run --offline yourcontext doctor --vault "$YOURCONTEXT_VAULT"
uv run --offline yourcontext pull search "project architecture" --vault "$YOURCONTEXT_VAULT"
```

PowerShell equivalent:
```powershell
uv run --offline yourcontext doctor --vault $env:YOURCONTEXT_VAULT
uv run --offline yourcontext pull search "project architecture" --vault $env:YOURCONTEXT_VAULT
```

## Pass Criteria
- All commands in Sections 1-4 exit `0` with `0` skipped tests and `0` public-readiness violations.
- Any real-vault smoke evidence summarizes exit codes and counts only, with zero private titles or local paths.
