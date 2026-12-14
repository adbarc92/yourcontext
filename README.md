# ctxvault — Local Context Vault

Loopback-only, Git-backed personal context vault CLI built to organize large disorganized LLM exports and personal notes 100% locally.

## Privacy Guarantees
- **Loopback-only HTTP:** Hard-rejects any URL whose host is not `127.0.0.1`, `localhost`, or `::1`, disables proxy/env inheritance (`trust_env=False`), and ignores cloud env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`, `HTTP_PROXY`).
- **Read-only source inputs:** `triage` and `ingest` never modify or delete your source files or exports.
- **Keep your vault outside cloud-agent workspaces:** Initialize your private vault in a separate folder (e.g., `D:\PrivateVault`), outside `e:\MajorProjects`.

## Full Pipeline Quickstart (Windows `pwsh`)

Run these commands in your own local PowerShell window (outside Antigravity):

```pwsh
cd E:\MajorProjects\UTILS\context-vault
uv sync

# 1. Initialize your private vault OUTSIDE e:\MajorProjects
uv run ctxvault init D:\PrivateVault

# 2. Stage 0 — Read-only triage (CPU, parallel SHA-256, safe zip inspection)
uv run ctxvault triage "D:\path\to\your\claude-context" --vault D:\PrivateVault

# 3. Verify your local LLM runner (LM Studio default: http://127.0.0.1:1234/v1)
uv run ctxvault doctor --vault D:\PrivateVault
# Or point at llama-server / Ollama:
# uv run ctxvault doctor --vault D:\PrivateVault --base-url http://127.0.0.1:8080/v1
# uv run ctxvault doctor --vault D:\PrivateVault --base-url http://127.0.0.1:11434/v1

# 4. Stage 1 — Ingest into 10_archive/ + 00_raw/assets/ (logical-ID dedupe, PDF/DOCX text, JSONL noise strip)
uv run ctxvault ingest --vault D:\PrivateVault

# 5. Stage 2 — Deterministic A/B/C signal tiering (+ optional near-duplicate report)
uv run ctxvault tier --vault D:\PrivateVault --near-dedupe

# 6. Stage 3a — Resumable, checkpointed claim extraction (start with Tier A or --limit 25 to benchmark)
uv run ctxvault extract --vault D:\PrivateVault --tiers A
uv run ctxvault extract --vault D:\PrivateVault --tiers A,B --limit 100

# 7. Stage 3b — Split-ownership synthesis into 20_context/ + 90_review/
#    (edit 20_context/aliases.yaml & 20_context/resolutions.yaml between runs; add --no-llm for instant deterministic mode)
uv run ctxvault synthesize --vault D:\PrivateVault --allow-dirty

# 8. Stage 4 — Deterministic budgeted export into 30_exports/ (CLAUDE.md, AGENTS.md, context-bundle.md)
uv run ctxvault export --vault D:\PrivateVault --format all
```

## Development & Verification

All tests use strictly synthetic dummy fixtures:

```pwsh
uv run python -m pytest -v
uv run python -m ruff check .
uv run python -m mypy src tests
```
