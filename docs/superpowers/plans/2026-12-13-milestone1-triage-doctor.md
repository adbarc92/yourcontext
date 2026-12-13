# Local Context Vault (`ctxvault`) — Milestone 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and verify Milestone 1 of `ctxvault` (`init`, `triage`, `doctor`) as a standalone, loopback-only Python CLI tested solely on synthetic fixtures so the owner can privately profile their 35.6 GB Claude archive and verify LM Studio / local runner health before Milestone 2 locks in Stage 1–4 adapters.

**Architecture:** A `uv`-managed Python 3.12+ package (`src/ctxvault/`) with strict loopback-only HTTP enforcement (`httpx`, `trust_env=False`), SQLite manifest/state storage (`.ctxvault/manifest.sqlite`, `.ctxvault/state.sqlite`), parallel streaming SHA-256 + safe `.zip` inspection (`triage.py`), dual full/redacted Markdown reporting (`reports.py`), and a synthetic-prompt local runner probe (`doctor.py`) exposed through Typer (`cli.py`). Milestone 2 (`ingest`, `tier`, `extract`, `synthesize`, `export`) gets its own plan after the owner runs Milestone 1 `triage` privately and shares only sanitized format counts.

**Tech Stack:** Python 3.12+, `uv`, `typer`, `rich`, `httpx`, `pydantic`, `pyyaml`, `sqlite3`, `pytest`, `ruff`, `mypy`.

**Spec:** [local-context-vault-design.md](file:///C:/Users/barclay/.gemini/antigravity/brain/c386c0c5-d6a4-45ab-8bbf-13c472b4882c/local-context-vault-design.md) (committed to `docs/superpowers/specs/2026-12-13-local-context-vault-design.md` in Task 1).

## Global Constraints

- Standalone Git repo at `e:\MajorProjects\UTILS\context-vault`; commit spec + plan on `main`, do all feature work on branch `feat/milestone1-triage-doctor`.
- Python tooling via `uv` only (`pyproject.toml`, `uv.lock`, `uv run pytest`, `uv run ruff check .`, `uv run mypy .`); never create `requirements.txt`.
- Loopback-only HTTP (`hostname in {"127.0.0.1", "localhost", "::1"}`), `httpx.Client(trust_env=False)`, ignoring `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`, `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`.
- All input paths passed to `triage` are strictly read-only; never touch or read any real user Claude files or paths outside the synthetic test `tmp_path`.
- All tests run strictly on synthetic dummy fixtures; no external network calls.

## Review Focus

1. **Path/filename canary leakage into `triage-stats-safe.md`:** Sensitive project/person names in folder names, filenames, zip member names, or error messages must never appear in `90_review/triage-stats-safe.md` (pinned in Task 4).
2. **Corrupt zips, locked/unreadable files, and symlink loops in the 35.6 GB dump:** Individual broken files must be recorded as `adapter_bucket="unreadable"` warnings in `manifest.sqlite` without aborting the triage scan (pinned in Task 3).
3. **Cloud env-var / proxy / URL-spoofing leakage:** Shell `HTTP_PROXY`, `OPENAI_BASE_URL`, or spoofed URLs like `http://127.0.0.1.evil.com` or `http://localhost@evil.com` must be ignored or hard-rejected before opening any socket (pinned in Task 1).
4. **Re-running `init` or `triage` on an existing vault:** `init` must never overwrite existing human-edited `config.toml`, `aliases.yaml`, or `resolutions.yaml`; re-running `triage` must update/replace run records cleanly without duplicating rows or mutating source inputs (pinned in Tasks 2 & 3).
5. **Local server quirks in `doctor`:** LM Studio / `llama-server` responses with fenced markdown JSON (` ```json ... ``` `), omitted `usage.completion_tokens`, empty `/v1/models` list (no model loaded), or `finish_reason="length"` must produce clear diagnostics rather than crashes (pinned in Task 5).

## File Structure

```text
e:\MajorProjects\UTILS\context-vault\
├── pyproject.toml
├── uv.lock
├── .gitignore
├── README.md
├── docs/superpowers/
│   ├── specs/2026-12-13-local-context-vault-design.md
│   └── plans/2026-12-13-milestone1-triage-doctor.md
├── src/ctxvault/
│   ├── __init__.py          # __version__
│   ├── config.py            # VaultConfig, LlmConfig, TriageConfig, load_config, save_config
│   ├── security.py          # LoopbackError, validate_loopback_url, create_local_http_client
│   ├── vault.py             # VaultPaths, init_vault
│   ├── db.py                # ManifestEntry, TriageRun, ManifestDB, StateDB
│   ├── triage.py            # TriageSummary, run_triage (parallel SHA-256, safe zip, noise/archive rules)
│   ├── reports.py           # write_triage_reports (full + redacted share-safe)
│   ├── doctor.py            # DoctorReport, run_doctor (loopback probe + synthetic JSON check)
│   └── cli.py               # Typer app: init, triage, doctor
└── tests/
    ├── conftest.py          # Synthetic corpus + mock loopback OpenAI HTTP server fixtures
    ├── test_config_security.py
    ├── test_vault_init.py
    ├── test_db.py
    ├── test_triage.py
    ├── test_reports.py
    ├── test_doctor.py
    └── test_cli.py
```

---

### Task 1: Standalone Repo Scaffolding, Config Model, & Loopback Security Guard

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\pyproject.toml`
- Create: `e:\MajorProjects\UTILS\context-vault\.gitignore`
- Create: `e:\MajorProjects\UTILS\context-vault\docs\superpowers\specs\2026-12-13-local-context-vault-design.md` (copy from approved artifact)
- Create: `e:\MajorProjects\UTILS\context-vault\docs\superpowers\plans\2026-12-13-milestone1-triage-doctor.md` (copy from this plan)
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\__init__.py`
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\config.py`
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\security.py`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_config_security.py`

**Interfaces:**
- Consumes: none.
- Produces:
  - `RawMode = Literal["hardlink", "copy", "reference"]`
  - `LlmConfig(base_url: str = "http://127.0.0.1:1234/v1", model: str = "auto", max_context_tokens: int = 16384, output_reserve_tokens: int = 2048, timeout_seconds: float = 120.0)`
  - `TriageConfig(max_zip_members: int = 50_000, max_zip_uncompressed_bytes: int = 20 * 1024**3, max_zip_ratio: float = 100.0, noise_dirs: list[str] = [...])`
  - `VaultConfig(raw_mode: RawMode = "hardlink", llm: LlmConfig = ..., triage: TriageConfig = ...)`
  - `load_config(path: Path) -> VaultConfig`
  - `save_config(config: VaultConfig, path: Path) -> None`
  - `class LoopbackError(ValueError)`
  - `validate_loopback_url(url: str) -> str`
  - `create_local_http_client(base_url: str, *, timeout_seconds: float = 120.0) -> httpx.Client`

- [ ] **Step 1: Initialize standalone repo, commit docs on `main`, and branch `feat/milestone1-triage-doctor`**

Create `e:\MajorProjects\UTILS\context-vault`, initialize Git with default branch `main`, copy the approved spec and plan into `docs/superpowers/`, commit them on `main`, then create and switch to `feat/milestone1-triage-doctor`. Create `pyproject.toml` (`requires-python = ">=3.12"`, runtime deps `typer>=0.12`, `rich>=13.7`, `httpx>=0.27`, `pydantic>=2.7`, `pyyaml>=6.0`, `tomli-w>=1.0`; `[dependency-groups] dev = ["pytest>=8.0", "ruff>=0.6", "mypy>=1.11", "types-pyyaml>=6.0"]`; `[project.scripts] ctxvault = "ctxvault.cli:app"`; hatchling or setuptools `src`-layout), `.gitignore`, and `src/ctxvault/__init__.py` (`__version__ = "0.1.0"`). Run `uv sync` to generate `uv.lock`.

- [ ] **Step 2: Write failing tests in `tests/test_config_security.py`**

```python
from pathlib import Path
import pytest
from ctxvault.config import VaultConfig, load_config, save_config
from ctxvault.security import LoopbackError, create_local_http_client, validate_loopback_url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:1234/v1",
        "http://localhost:11434/v1",
        "http://[::1]:8080/v1",
        "https://127.0.0.1:8443/v1",
    ],
)
def test_validate_loopback_url_accepts_loopback(url: str) -> None:
    assert validate_loopback_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.openai.com/v1",
        "http://127.0.0.1.evil.com:1234/v1",
        "http://localhost@evil.com/v1",
        "http://192.168.1.10:1234/v1",
        "http://0.0.0.0:1234/v1",
        "ftp://127.0.0.1:1234/v1",
        "not-a-url",
    ],
)
def test_validate_loopback_url_rejects_non_loopback(bad_url: str) -> None:
    with pytest.raises(LoopbackError):
        validate_loopback_url(bad_url)


def test_http_client_ignores_env_proxies_and_cloud_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://evil-proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-proxy.example:8080")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-should-be-ignored")

    with create_local_http_client("http://127.0.0.1:1234/v1", timeout_seconds=5.0) as client:
        assert client._trust_env is False
        assert str(client.base_url).rstrip("/") == "http://127.0.0.1:1234/v1"
        assert "Authorization" not in client.headers


def test_config_round_trip_and_loopback_validation(tmp_path: Path) -> None:
    cfg = VaultConfig()
    cfg_path = tmp_path / "config.toml"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded == cfg

    bad_toml = cfg_path.read_text(encoding="utf-8").replace("127.0.0.1:1234", "api.openai.com")
    cfg_path.write_text(bad_toml, encoding="utf-8")
    with pytest.raises(LoopbackError):
        load_config(cfg_path)
```

- [ ] **Step 3: Run test to verify it fails**

Run: `uv run pytest tests/test_config_security.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ctxvault.config'`.

- [ ] **Step 4: Implement `src/ctxvault/security.py` and `src/ctxvault/config.py`**

- In `security.py`: implement `LoopbackError`, `validate_loopback_url(url: str) -> str` (using `urllib.parse.urlparse`, allowing only `scheme in {"http", "https"}` and `parsed.hostname in {"127.0.0.1", "localhost", "::1"}` with no non-empty `username`/`password`), and `create_local_http_client(base_url: str, *, timeout_seconds: float = 120.0) -> httpx.Client` (calls `validate_loopback_url`, returns `httpx.Client(base_url=clean_url, timeout=timeout_seconds, trust_env=False)`).
- In `config.py`: implement Pydantic v2 models `LlmConfig` (validating `base_url` via `validate_loopback_url`), `TriageConfig` (default `noise_dirs = ["node_modules", ".git", "debug", "file-history", "shell-snapshots", "__pycache__", ".venv", "venv"]`), and `VaultConfig`; implement `load_config(path: Path) -> VaultConfig` (`tomllib.loads`) and `save_config(config: VaultConfig, path: Path) -> None` (`tomli_w.dumps`).

- [ ] **Step 5: Run tests, lint, and typecheck**

Run: `uv run pytest tests/test_config_security.py -v && uv run ruff check . && uv run mypy src tests`
Expected: All tests PASS, 0 ruff errors, 0 mypy errors.

- [ ] **Step 6: Commit**

```pwsh
git add pyproject.toml uv.lock .gitignore src/ctxvault/__init__.py src/ctxvault/config.py src/ctxvault/security.py tests/test_config_security.py
git commit -m "feat: scaffold ctxvault repo with config and loopback security guard"
```

---

### Task 2: Vault Initialization & SQLite Schema (`vault.py`, `db.py`)

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\vault.py`
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\db.py`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_vault_init.py`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_db.py`

**Interfaces:**
- Consumes: `RawMode`, `VaultConfig`, `save_config` from `ctxvault.config`.
- Produces:
  - `VaultPaths(root, meta_dir, config_path, manifest_db_path, state_db_path, claims_path, logs_dir, raw_assets_dir, archive_dir, context_dir, manual_context_dir, exports_dir, review_dir, aliases_path, resolutions_path)` (frozen dataclass)
  - `resolve_vault_paths(vault_dir: Path) -> VaultPaths`
  - `init_vault(vault_dir: Path, *, use_git: bool = True, raw_mode: RawMode = "hardlink") -> VaultPaths`
  - `AdapterBucket = Literal["anthropic_export", "claude_code", "document", "artifact", "binary_asset", "archive_unpacked_later", "noise_dir", "unreadable"]`
  - `ManifestEntry(entry_id, run_id, input_root, relpath, container_relpath, is_zip_member, extension, size_bytes, sha256, mtime_iso, adapter_bucket, is_noise_dir, is_duplicate, duplicate_of_sha256, token_estimate, warning)` (frozen dataclass)
  - `TriageRun(run_id, started_at, finished_at, input_roots_json, total_entries, total_bytes, unique_bytes, duplicate_bytes, warning_count)` (frozen dataclass)
  - `class ManifestDB`: `init_schema()`, `start_run(input_roots: list[str]) -> str`, `finish_run(run: TriageRun) -> None`, `insert_entries(entries: Sequence[ManifestEntry]) -> None`, `latest_run() -> TriageRun | None`, `iter_entries(run_id: str) -> list[ManifestEntry]`, `close()`
  - `class StateDB`: `init_schema()`, `close()` (creates Milestone 2 checkpoint tables `extraction_checkpoints` & `synthesis_runs` upfront so vault init creates valid DBs).

- [ ] **Step 1: Write failing tests in `tests/test_vault_init.py` and `tests/test_db.py`**

In `tests/test_vault_init.py`:
```python
from pathlib import Path
from ctxvault.config import load_config
from ctxvault.vault import init_vault


def test_init_vault_creates_expected_layout_and_git(tmp_path: Path) -> None:
    vault = tmp_path / "private-vault"
    paths = init_vault(vault, use_git=True, raw_mode="hardlink")

    assert (vault / ".git").is_dir()
    assert paths.raw_assets_dir.is_dir()
    for sub in ("anthropic-chats", "anthropic-projects", "anthropic-memories", "claude-code", "documents", "artifacts"):
        assert (paths.archive_dir / sub).is_dir()
    for sub in ("manual", "projects", "topics", "entities"):
        assert (paths.context_dir / sub).is_dir()
    assert paths.exports_dir.is_dir()
    assert paths.review_dir.is_dir()
    assert paths.aliases_path.is_file()
    assert paths.resolutions_path.is_file()
    assert paths.manifest_db_path.is_file()
    assert paths.state_db_path.is_file()
    assert load_config(paths.config_path).raw_mode == "hardlink"

    gitignore = (vault / ".gitignore").read_text(encoding="utf-8")
    assert ".ctxvault/" in gitignore
    assert "00_raw/assets/" in gitignore


def test_init_vault_is_idempotent_and_preserves_human_files(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    paths.aliases_path.write_text("entities:\n  Alpha: [alpha]\n", encoding="utf-8")
    paths.resolutions_path.write_text("conflicts: {}\nrejected_claims: []\n", encoding="utf-8")
    paths.config_path.write_text(paths.config_path.read_text(encoding="utf-8").replace("16384", "32768"), encoding="utf-8")

    init_vault(vault, use_git=False, raw_mode="copy")

    assert "Alpha" in paths.aliases_path.read_text(encoding="utf-8")
    assert "rejected_claims" in paths.resolutions_path.read_text(encoding="utf-8")
    assert load_config(paths.config_path).llm.max_context_tokens == 32768
```

In `tests/test_db.py`: test `ManifestDB.init_schema()`, `start_run()`, `insert_entries()` (with 2 entries sharing a `sha256`), `finish_run()`, `latest_run()`, `iter_entries(run_id)`, and `StateDB.init_schema()` verifying WAL journal mode and expected tables exist.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_vault_init.py tests/test_db.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `src/ctxvault/db.py` and `src/ctxvault/vault.py`**

- In `db.py`: implement `ManifestEntry`, `TriageRun`, `ManifestDB`, and `StateDB` using `sqlite3` with `PRAGMA journal_mode=WAL;` and `PRAGMA foreign_keys=ON;`. Include tables `triage_runs`, `manifest_entries` (indexed on `run_id`, `sha256`, `extension`, `adapter_bucket`), and `superseded_sources` (ready for Milestone 2 logical-ID dedupe) in `manifest.sqlite`, and `extraction_checkpoints` in `state.sqlite`.
- In `vault.py`: implement `VaultPaths`, `resolve_vault_paths`, and `init_vault`. Create all directories with `exist_ok=True`; write `.gitignore`, `.ctxvault/config.toml`, `20_context/aliases.yaml`, and `20_context/resolutions.yaml` **only if they do not already exist**; initialize both SQLite DB schemas; if `use_git` is True and `(vault_dir / ".git")` does not exist, run `git init` via `subprocess.run(["git", "init"], cwd=vault_dir, check=True, capture_output=True)`.

- [ ] **Step 4: Run tests, lint, and typecheck**

Run: `uv run pytest tests/test_vault_init.py tests/test_db.py -v && uv run ruff check . && uv run mypy src tests`
Expected: All PASS.

- [ ] **Step 5: Commit**

```pwsh
git add src/ctxvault/db.py src/ctxvault/vault.py tests/test_vault_init.py tests/test_db.py
git commit -m "feat: add vault initialization and sqlite manifest/state schemas"
```

---

### Task 3: Deterministic Triage Scanner (`triage.py`)

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\triage.py`
- Create: `e:\MajorProjects\UTILS\context-vault\tests\conftest.py`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_triage.py`

**Interfaces:**
- Consumes: `TriageConfig` (`config.py`), `resolve_vault_paths` (`vault.py`), `ManifestDB`, `ManifestEntry`, `TriageRun`, `AdapterBucket` (`db.py`).
- Produces:
  - `TriageSummary(run_id, total_entries, total_bytes, unique_bytes, duplicate_bytes, duplicate_count, warning_count, estimated_text_tokens, by_extension, by_bucket, non_zip_archives, noise_dir_bytes)` (frozen dataclass)
  - `run_triage(input_paths: Sequence[Path], vault_dir: Path, config: TriageConfig | None = None, *, workers: int | None = None) -> TriageSummary`

- [ ] **Step 1: Create synthetic corpus fixture in `tests/conftest.py` and failing tests in `tests/test_triage.py`**

In `tests/conftest.py`, add a `synthetic_corpus(tmp_path: Path) -> Path` fixture containing:
- An Anthropic-style `.zip` export (`claude-export.zip`) holding `conversations.json`, `projects.json`, `memories.json`, plus a nested `.zip` (`nested.zip`) inside it.
- A duplicate copy of `conversations.json` unpacked on disk (identical bytes → tests cross-zip/disk SHA-256 dedupe).
- A fake `.claude/` tree with `CLAUDE.md`, `memory/prefs.md`, `projects/demo/session.jsonl`, and noise dirs `debug/trace.log` & `file-history/snap.txt`.
- Loose files: `notes.md`, `report.pdf` (dummy bytes), `doc.docx` (dummy bytes), `photo.png` (dummy bytes), `old-backup.7z` and `archive.tar.gz` (flagged as `archive_unpacked_later`).
- A corrupt `.zip` (`broken.zip` with invalid bytes) and a zip-slip `.zip` (member named `../../evil.txt`).

In `tests/test_triage.py`, assert:
1. Exact deduplication math (`duplicate_count >= 1`, `unique_bytes + duplicate_bytes == total_bytes` over readable non-container entries).
2. Anthropic zip members are inspected without extracting files onto disk and classified as `anthropic_export`.
3. `CLAUDE.md` / `memory/prefs.md` / `session.jsonl` are classified as `claude_code`; `debug/trace.log` & `file-history/snap.txt` are classified as `noise_dir` with `is_noise_dir=True`.
4. `.7z`, `.tar.gz`, and nested `.zip` are flagged as `archive_unpacked_later`.
5. `broken.zip` and zip-slip member `../../evil.txt` produce `unreadable` warning entries without crashing `run_triage`; zip-bomb guard (`max_zip_members=2` override) trips cleanly with a warning.
6. Read-only invariant: input tree file list, sizes, and SHA-256 hashes before and after `run_triage` are identical.
7. Re-running `run_triage` creates a new `run_id` whose `iter_entries(run_id)` has the exact expected entry count (no cross-run row inflation).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_triage.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ctxvault.triage'`.

- [ ] **Step 3: Implement `src/ctxvault/triage.py`**

Implement `TriageSummary` and `run_triage(...)`:
- Walk each input path with `os.walk(..., followlinks=False)` (avoids symlink/junction loops; skips/warns on unreadable dirs/files via `onerror`).
- Hash loose files in parallel using `concurrent.futures.ThreadPoolExecutor(max_workers=workers or min(16, (os.cpu_count() or 4)))` streaming 1 MiB chunks (`hashlib.sha256`).
- For `.zip` files (not inside `noise_dirs`): open via `zipfile.ZipFile` in read-only mode, enforce `max_zip_members`, `max_zip_uncompressed_bytes`, and `max_zip_ratio` (skip & emit `unreadable` warning if tripped or `BadZipFile`/`RuntimeError` password-protected). For each non-directory member: reject zip-slip paths (`PurePosixPath` starting with `/` or containing `..` parts → `unreadable` warning), stream SHA-256 from `zf.open(info)`, classify adapter bucket (detecting Anthropic export zip if bundle contains `conversations.json`, `projects.json`, or `memories.json`; flagging nested `.zip`/`.7z`/`.tar.gz` as `archive_unpacked_later`).
- Adapter bucket classification rules:
  - Inside any path component in `config.noise_dirs` → `noise_dir` (`is_noise_dir=True`).
  - Extension in `{".7z", ".rar", ".tar", ".tgz", ".gz", ".bz2", ".xz"}` (or nested `.zip`) → `archive_unpacked_later`.
  - Filename in `{"conversations.json", "projects.json", "memories.json", "users.json"}` → `anthropic_export`.
  - Filename `CLAUDE.md`, or path under `.claude/` / `memory/` with `.md`/`.jsonl` → `claude_code`.
  - Extension in `{".pdf", ".docx", ".doc", ".rtf", ".html", ".htm", ".md", ".txt"}` → `document`.
  - Extension in `{".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".yaml", ".yml", ".toml", ".sql", ".sh", ".ps1", ".css", ".xml", ".csv"}` → `artifact`.
  - Everything else → `binary_asset`.
- Estimate tokens for text-like extensions (`int(size_bytes / 3.5)`); `0` for binaries/noise/unreadable.
- Mark second+ occurrences of the same `sha256` (within the run, deterministic sorted order by `(relpath, container_relpath)`) as `is_duplicate=True`, `duplicate_of_sha256=sha256`.
- Persist all entries and `TriageRun` in `ManifestDB` and return `TriageSummary`.

- [ ] **Step 4: Run tests, lint, and typecheck**

Run: `uv run pytest tests/test_triage.py -v && uv run ruff check . && uv run mypy src tests`
Expected: All PASS.

- [ ] **Step 5: Commit**

```pwsh
git add src/ctxvault/triage.py tests/conftest.py tests/test_triage.py
git commit -m "feat: implement parallel streaming Stage 0 triage scanner with zip guards"
```

---

### Task 4: Full & Redacted Share-Safe Triage Reports (`reports.py`)

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\reports.py`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_reports.py`

**Interfaces:**
- Consumes: `resolve_vault_paths` (`vault.py`), `ManifestDB`, `ManifestEntry` (`db.py`), `TriageSummary` (`triage.py`).
- Produces:
  - `write_triage_reports(db: ManifestDB, vault_dir: Path, summary: TriageSummary) -> tuple[Path, Path]` — returns `(full_report_path, safe_stats_path)`.

- [ ] **Step 1: Write failing tests in `tests/test_reports.py` including adversarial canary leakage test**

```python
from pathlib import Path
from ctxvault.db import ManifestDB
from ctxvault.reports import write_triage_reports
from ctxvault.triage import run_triage
from ctxvault.vault import init_vault


def test_triage_reports_full_vs_zero_leak_redacted(tmp_path: Path) -> None:
    canaries = [
        "CANARY_SECRET_DIR_991",
        "CANARY_PRIVATE_FILENAME_772",
        "CANARY_CUSTOM_EXT_XYZ999",
        "CANARY_BODY_CONTENT_553",
        "CANARY_CORRUPT_NAME_884",
    ]
    src = tmp_path / "inputs" / canaries[0]
    src.mkdir(parents=True)
    (src / f"{canaries[1]}.md").write_text(canaries[3], encoding="utf-8")
    (src / f"file.{canaries[2]}").write_bytes(b"12345")
    (src / f"{canaries[4]}.zip").write_bytes(b"not-a-valid-zip")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([tmp_path / "inputs"], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        full_path, safe_path = write_triage_reports(db, vault, summary)
    finally:
        db.close()

    full_text = full_path.read_text(encoding="utf-8")
    safe_text = safe_path.read_text(encoding="utf-8")

    # Full local report has local paths and breakdown tables
    assert canaries[1] in full_text
    assert "## Breakdown by Adapter Bucket" in full_text
    assert "## Top Largest Files" in full_text

    # Redacted share-safe report MUST NEVER contain any canary string, path, or filename
    assert "## Aggregate Totals" in safe_text
    assert "## Breakdown by Adapter Bucket" in safe_text
    assert "## Breakdown by Extension" in safe_text
    assert "## Size Distribution" in safe_text
    assert "DO NOT" not in safe_text or "safe to share" in safe_text.lower()
    for canary in canaries:
        assert canary not in safe_text, f"Leak detected in safe report: {canary}"
        assert canary.lower() not in safe_text.lower()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_reports.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ctxvault.reports'`.

- [ ] **Step 3: Implement `src/ctxvault/reports.py`**

Implement `write_triage_reports(db: ManifestDB, vault_dir: Path, summary: TriageSummary) -> tuple[Path, Path]`:
- `90_review/triage-report.md` (local-only, clearly labeled `LOCAL ONLY — contains file paths`):
  - Aggregate totals (files/entries, total GB/MB, unique GB/MB, duplicate savings GB/MB & %, estimated text tokens, warnings).
  - Breakdown tables by `adapter_bucket`, by `extension`, non-zip archives list, noise-dir summary, top 30 largest files (with `relpath` / `container_relpath`), and warnings list.
- `90_review/triage-stats-safe.md` (clearly labeled `REDACTED — aggregate stats only; safe to share`):
  - Strictly emits **only** aggregate numbers and fixed/allowlisted labels:
    - Aggregate totals & duplicate %
    - Breakdown by fixed `AdapterBucket` enum values
    - Breakdown by **allowlisted known file extensions** (e.g., `.json`, `.jsonl`, `.md`, `.txt`, `.html`, `.htm`, `.pdf`, `.docx`, `.doc`, `.rtf`, `.zip`, `.7z`, `.tar`, `.gz`, `.tgz`, `.rar`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg`, `.mp3`, `.wav`, `.mp4`, `.py`, `.js`, `.ts`, `.tsx`, `.jsx`, `.yaml`, `.yml`, `.toml`, `.csv`, `.xml`, `.sql`, `.sh`, `.ps1`, `.log`, `(none)` — any unknown/custom extension is bucketed under `(other)` so weird filenames can never leak via extension!).
    - Size histogram (`<10 KB`, `10 KB–100 KB`, `100 KB–1 MB`, `1 MB–10 MB`, `10 MB–100 MB`, `>=100 MB`).
    - Noise-dir category totals (grouped only by fixed `TriageConfig.noise_dirs` names, never custom folder names).
    - Warning count grouped only by fixed warning category codes (`corrupt_zip`, `zip_slip`, `zip_bomb`, `password_zip`, `unreadable_io`, `other_warning`)—never raw exception strings containing file paths!

- [ ] **Step 4: Run tests, lint, and typecheck**

Run: `uv run pytest tests/test_reports.py -v && uv run ruff check . && uv run mypy src tests`
Expected: All PASS.

- [ ] **Step 5: Commit**

```pwsh
git add src/ctxvault/reports.py tests/test_reports.py
git commit -m "feat: generate full local and leak-checked redacted triage reports"
```

---

### Task 5: Local LLM Runner Health Check (`doctor.py`)

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\doctor.py`
- Modify: `e:\MajorProjects\UTILS\context-vault\tests\conftest.py` (add mock loopback OpenAI HTTP server fixture on `127.0.0.1:0`)
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_doctor.py`

**Interfaces:**
- Consumes: `load_config` (`config.py`), `create_local_http_client`, `validate_loopback_url`, `LoopbackError` (`security.py`), `resolve_vault_paths` (`vault.py`).
- Produces:
  - `DoctorReport(ok, base_url, available_models, selected_model, json_valid, latency_seconds, completion_tokens, tokens_per_second, finish_reason, warnings, error)` (frozen dataclass)
  - `run_doctor(vault_dir: Path | None = None, *, base_url: str | None = None, model: str | None = None, timeout_seconds: float = 30.0) -> DoctorReport`

- [ ] **Step 1: Add local mock OpenAI HTTP server fixture to `tests/conftest.py` and write failing tests in `tests/test_doctor.py`**

In `tests/conftest.py`, add a lightweight `threading`-based `http.server.HTTPServer(("127.0.0.1", 0), ...)` fixture configurable per-test for `/v1/models` and `/v1/chat/completions` payloads.

In `tests/test_doctor.py`, test:
1. Happy path with clean JSON response + `usage.completion_tokens`: `report.ok is True`, `report.json_valid is True`, `report.tokens_per_second > 0`, `report.selected_model == "qwen3-14b"`.
2. Markdown-fenced JSON response (` ```json\n{"status": "ok", "items": ["a"]}\n``` `) and omitted `usage`: `report.ok is True`, `report.json_valid is True`, `report.tokens_per_second is None` (no crash).
3. Empty `/v1/models` (`{"data": []}` — LM Studio running with no model loaded): `report.ok is False`, clear warning/error mentioning no loaded model.
4. Invalid/non-JSON model reply: `report.ok is False`, `report.json_valid is False`.
5. `finish_reason == "length"`: populates a truncation warning in `report.warnings`.
6. Non-loopback `base_url="https://api.openai.com/v1"` raises `LoopbackError` before any HTTP call.
7. Unreachable loopback port returns `DoctorReport(ok=False, error=...)` cleanly (no unhandled `httpx.ConnectError`).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_doctor.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ctxvault.doctor'`.

- [ ] **Step 3: Implement `src/ctxvault/doctor.py`**

- Resolve `base_url` and `model` from CLI overrides or `load_config(resolve_vault_paths(vault_dir).config_path)` (defaulting to `http://127.0.0.1:1234/v1` and `"auto"` if `vault_dir` is None).
- Enforce `validate_loopback_url(base_url)` upfront (re-raise `LoopbackError` immediately).
- Use `create_local_http_client(base_url, timeout_seconds=timeout_seconds)`:
  1. `GET /models`: parse `data[*].id`. If empty, return `DoctorReport(ok=False, error="No models loaded on local server...")`. If `model == "auto"`, select `available_models[0]`; if configured `model` not in `available_models`, add a warning and try it anyway.
  2. `POST /chat/completions` with a tiny, purely synthetic built-in probe prompt (zero vault data) requesting `{"status": "ok", "items": ["synthetic"]}` with `temperature=0`, `max_tokens=128`.
  3. Strip optional markdown ` ```json ... ``` ` fences, validate JSON object contains `"status": "ok"` and list `"items"`.
  4. Extract `finish_reason` (warn if `"length"`), `usage.completion_tokens`, and compute `tokens_per_second` when available.

- [ ] **Step 4: Run tests, lint, and typecheck**

Run: `uv run pytest tests/test_doctor.py -v && uv run ruff check . && uv run mypy src tests`
Expected: All PASS.

- [ ] **Step 5: Commit**

```pwsh
git add src/ctxvault/doctor.py tests/conftest.py tests/test_doctor.py
git commit -m "feat: add loopback-only local LLM doctor health check"
```

---

### Task 6: Typer CLI (`cli.py`), Private-Run README, & Full Verification

**Files:**
- Create: `e:\MajorProjects\UTILS\context-vault\src\ctxvault\cli.py`
- Create: `e:\MajorProjects\UTILS\context-vault\README.md`
- Test: `e:\MajorProjects\UTILS\context-vault\tests\test_cli.py`

**Interfaces:**
- Consumes: `init_vault` (`vault.py`), `load_config` (`config.py`), `ManifestDB` (`db.py`), `run_triage` (`triage.py`), `write_triage_reports` (`reports.py`), `run_doctor` (`doctor.py`), `LoopbackError` (`security.py`).
- Produces:
  - `app: typer.Typer` with commands:
    - `ctxvault init <vault_dir> [--no-git] [--raw-mode hardlink|copy|reference]`
    - `ctxvault triage <input_paths...> --vault <vault_dir> [--workers N]`
    - `ctxvault doctor [--vault <vault_dir>] [--base-url URL] [--model MODEL]`

- [ ] **Step 1: Write failing end-to-end CLI tests in `tests/test_cli.py`**

Using `typer.testing.CliRunner`:
1. `ctxvault init <vault> --no-git` exits `0` and creates vault dirs & config.
2. `ctxvault triage <synthetic_corpus> --vault <vault>` exits `0`, prints summary table, and writes both `90_review/triage-report.md` and `90_review/triage-stats-safe.md`.
3. `ctxvault doctor --vault <vault> --base-url <mock_server_url>` exits `0` and prints model & tok/s.
4. `ctxvault doctor --base-url https://api.openai.com/v1` exits non-zero (`exit_code != 0`) with a clear loopback-only refusal message.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_cli.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ctxvault.cli'`.

- [ ] **Step 3: Implement `src/ctxvault/cli.py` and `README.md`**

- In `cli.py`: wire `init`, `triage`, and `doctor` cleanly with Rich summary tables and clear non-zero exit codes on `LoopbackError`, missing vault/input paths, or failed `doctor` checks.
- In `README.md`: concise Windows `pwsh` runbook showing:
  1. Initializing a private vault outside `e:\MajorProjects` (e.g., `D:\PrivateVault` or `C:\Users\<you>\context-vault`)
  2. Running `uv run ctxvault triage <your-claude-dump-path> --vault <your-vault>`
  3. Inspecting `90_review/triage-report.md` locally vs. optionally sharing `90_review/triage-stats-safe.md`
  4. Verifying LM Studio (`http://127.0.0.1:1234/v1`), `llama-server` (`http://127.0.0.1:8080/v1`), or Ollama (`http://127.0.0.1:11434/v1`) with `uv run ctxvault doctor --vault <your-vault>`

- [ ] **Step 4: Run full test suite, CLI smoke check, lint, and typecheck**

Run:
```pwsh
uv run pytest -v
uv run ruff check .
uv run mypy src tests
uv run ctxvault --help
```
Expected: All tests PASS, 0 ruff errors, 0 mypy errors, CLI help prints `init`, `triage`, `doctor`.

- [ ] **Step 5: Commit**

```pwsh
git add src/ctxvault/cli.py README.md tests/test_cli.py
git commit -m "feat: wire ctxvault CLI for Milestone 1 init, triage, and doctor"
```
