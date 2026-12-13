# ctxvault — Local Context Vault

Loopback-only, Git-backed personal context vault CLI built to organize large disorganized LLM exports and personal notes 100% locally.

## Privacy Guarantees
- **Loopback-only HTTP:** Hard-rejects any URL whose host is not `127.0.0.1`, `localhost`, or `::1`, disables proxy/env inheritance (`trust_env=False`), and ignores cloud env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `HTTP_PROXY`).
- **Read-only source inputs:** `triage` never modifies or deletes your source files or exports.
- **Keep your vault outside cloud-agent workspaces:** Initialize your private vault in a separate folder (e.g., `D:\PrivateVault` or `C:\Users\<you>\context-vault`), outside `e:\MajorProjects`.

## Milestone 1 Quickstart (Windows `pwsh`)

Run these commands in your own local PowerShell window (outside Antigravity):

```pwsh
cd E:\MajorProjects\UTILS\context-vault
uv sync

# 1. Initialize your private vault OUTSIDE e:\MajorProjects
uv run ctxvault init D:\PrivateVault

# 2. Run Stage 0 triage (read-only, 0 GPU, parallel SHA-256 + safe zip inspection)
uv run ctxvault triage "D:\path\to\your\claude-context" --vault D:\PrivateVault

# 3. Inspect results locally:
#    - Full report (LOCAL ONLY, contains paths): D:\PrivateVault\90_review\triage-report.md
#    - Redacted aggregate stats (safe to share): D:\PrivateVault\90_review\triage-stats-safe.md

# 4. Verify your local LLM runner (LM Studio default: http://127.0.0.1:1234/v1)
uv run ctxvault doctor --vault D:\PrivateVault
# Or point at llama-server / Ollama:
# uv run ctxvault doctor --vault D:\PrivateVault --base-url http://127.0.0.1:8080/v1
# uv run ctxvault doctor --vault D:\PrivateVault --base-url http://127.0.0.1:11434/v1
```

## Development & Verification

All tests use strictly synthetic dummy fixtures:

```pwsh
uv run python -m pytest -v
uv run python -m ruff check .
uv run python -m mypy src tests
```
