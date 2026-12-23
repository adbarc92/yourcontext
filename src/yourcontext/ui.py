"""Hardened loopback-only local browser UI for yourcontext (`yourcontext ui`).

Security model:

* The HTTP server only ever binds ``127.0.0.1`` (never ``0.0.0.0`` or an external interface).
* Every request must carry a loopback ``Host`` header for this exact port, which defeats
  DNS-rebinding attacks that try to read the page (and its token) from a hostile origin.
* Every ``/api/*`` request must additionally carry a per-launch random ``X-YourContext-Token``
  header (compared in constant time) and, when an ``Origin`` header is present, it must be
  a loopback origin for this port. Custom headers cannot be sent cross-origin without a
  CORS preflight, which this server never approves, so CSRF is blocked as well.
* The single HTML page is served with a strict Content-Security-Policy and loads zero
  external scripts, stylesheets, fonts, or images.
* File previews are restricted to an allowlist of compiled export files in ``30_exports/``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from types import TracebackType
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import yaml

from yourcontext.config import RawMode
from yourcontext.db import ManifestDB
from yourcontext.detect import detect_local_runners
from yourcontext.export import ExportResult, run_export
from yourcontext.extract import run_extract
from yourcontext.guides import EXPORTS_FOLDER_NAME, PROVIDER_GUIDES, check_cloud_sync_path
from yourcontext.index import FastSearchHit, SearchIndex, _build_fts5_query
from yourcontext.ingest import run_ingest
from yourcontext.llm import LlmClientError
from yourcontext.llm_guides import LLM_SETUP_GUIDES, MODEL_RECOMMENDATIONS
from yourcontext.mcp_server import generate_client_config
from yourcontext.models import SignalTier, parse_frontmatter_doc
from yourcontext.picker import open_in_file_manager, pick_files, pick_folder
from yourcontext.privacy_firewall import (
    MCP_AUDIT_FILENAME,
    AliasMap,
    PrivacyFirewall,
)
from yourcontext.profile import DomainSignal, ProfileOptions, build_profile
from yourcontext.reports import write_triage_reports
from yourcontext.review_api import (
    ReviewError,
    accept_alias,
    load_review_state,
    promote_claim,
    reject_claim,
    resolve_conflict,
)
from yourcontext.security import LoopbackError, validate_loopback_url
from yourcontext.synthesize import DirtyContextError, run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault, resolve_existing_vault_paths, resolve_vault_paths

LOOPBACK_HOST = "127.0.0.1"
TOKEN_HEADER = "X-YourContext-Token"
TOKEN_PLACEHOLDER = "{{YOURCONTEXT_TOKEN}}"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'"
)

PREVIEW_ALLOWLIST: frozenset[str] = frozenset({"CLAUDE.md", "AGENTS.md", "context-bundle.md"})
_EXPORT_FILENAMES: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md", "context-bundle.md")

_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost)(?::(?P<port>\d{1,5}))?$", re.IGNORECASE)
_ORIGIN_RE = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost)(?::(?P<port>\d{1,5}))?$", re.IGNORECASE
)

_MAX_BODY_BYTES = 256 * 1024
_MAX_PREVIEW_BYTES = 5 * 1024 * 1024
_MAX_INPUTS = 64
_MAX_PATH_CHARS = 4096
_MAX_LABEL_CHARS = 96
_VALID_TIERS: tuple[SignalTier, ...] = ("A", "B", "C")
_VALID_RAW_MODES: tuple[RawMode, ...] = ("hardlink", "copy", "reference")
_DEFAULT_VAULT_NAME = "yourcontext-vault"

_MAX_REVIEW_IDS = 64
_MAX_RULE_CHARS = 4000
_MAX_NOTE_CHARS = 1000

# Native dialogs are modal; never let two of them stack up from concurrent requests.
_PICKER_LOCK = threading.Lock()
# Only one "Apply Changes & Rebuild Exports" may run at a time (it rewrites 20_context/).
_APPLY_LOCK = threading.Lock()

_Json = dict[str, Any]
_Response = tuple[int, _Json]


class _ApiError(Exception):
    """An expected request failure carrying an HTTP status and a friendly message."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class _ApiRequest:
    query: dict[str, list[str]]
    body: _Json


@dataclass(frozen=True)
class _RunRequest:
    inputs: list[Path]
    vault: Path
    skip_llm: bool
    base_url: str | None
    model: str | None
    tiers: list[SignalTier]
    limit: int | None
    no_synth_llm: bool
    raw_mode: RawMode | None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _short_label(label: object) -> str:
    flat = " ".join(str(label).split())
    if len(flat) <= _MAX_LABEL_CHARS:
        return flat
    return "..." + flat[-(_MAX_LABEL_CHARS - 3) :]


def _load_index_template() -> str:
    asset = resources.files("yourcontext").joinpath("ui_assets").joinpath("index.html")
    return asset.read_text(encoding="utf-8")


def _to_path(raw: str, *, field: str) -> Path:
    """Turn user-supplied text into a Path, tolerating quotes pasted from Explorer."""
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose a {field}.")
    if "\x00" in cleaned or len(cleaned) > _MAX_PATH_CHARS:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"That {field} path is not valid.")
    try:
        return Path(cleaned).expanduser()
    except RuntimeError:
        return Path(cleaned)


def _require_str(body: _Json, key: str, *, field: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose a {field}.")
    return value


def _optional_str(body: _Json, key: str, *, max_chars: int = 512) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"'{key}' must be text.")
    cleaned = value.strip()
    if len(cleaned) > max_chars:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"'{key}' is too long.")
    return cleaned or None


def _body_bool(body: _Json, key: str, *, default: bool) -> bool:
    value = body.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"'{key}' must be true or false.")
    return value


def _body_choice(body: _Json, key: str, choices: tuple[str, ...], *, default: str) -> str:
    value = body.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str) or value not in choices:
        allowed = ", ".join(choices)
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"'{key}' must be one of: {allowed}.")
    return value


def _query_str(req: _ApiRequest, key: str, *, field: str) -> str:
    values = req.query.get(key, [])
    if key == "vault":
        values = values + req.query.get("vault_dir", [])
    if not values or not values[0].strip():
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose a {field}.")
    if len(values) > 1:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Only one '{key}' value is allowed.")
    return values[0]


def _safe_exists(path: Path) -> tuple[bool, bool]:
    try:
        return path.exists(), path.is_dir()
    except (OSError, ValueError):
        return False, False


def _sqlite_rows(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    """Run a read-only query, returning [] if the DB or table does not exist yet."""
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(db_path, timeout=2.0)
    except sqlite3.Error:
        return []
    try:
        return [tuple(row) for row in conn.execute(sql).fetchall()]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _count_nonblank_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    count = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip():
                count += 1
    return count


def _friendly_error(exc: BaseException) -> str:
    if isinstance(exc, LlmClientError):
        return (
            "Couldn't get an answer from your local AI. Make sure LM Studio, Ollama, or "
            "llama-server is running with a model loaded (use 'Check if Local AI is running'), "
            f"or choose 'Organize & Archive Only'. Details: {exc}"
        )
    if isinstance(exc, LoopbackError):
        return f"For your privacy, yourcontext only talks to AI running on this computer. {exc}"
    if isinstance(exc, DirtyContextError):
        return (
            "Your vault's 20_context/ folder has edits that are not committed to Git yet, so "
            "yourcontext paused to avoid overwriting them. Commit (or undo) those edits, then "
            f"try again. Details: {exc}"
        )
    if isinstance(exc, subprocess.CalledProcessError):
        detail = (exc.stderr or "").strip() if isinstance(exc.stderr, str) else ""
        return f"A Git command failed: {detail or exc}"
    if isinstance(exc, PermissionError):
        return f"yourcontext doesn't have permission to use that folder: {exc}"
    message = str(exc).strip()
    return message or f"Unexpected error ({type(exc).__name__})."


# ---------------------------------------------------------------------------
# Vault status
# ---------------------------------------------------------------------------


def _vault_status(vault: Path) -> _Json:
    paths = resolve_existing_vault_paths(vault)
    initialized = paths.config_path.is_file()

    total_rows = _sqlite_rows(paths.manifest_db_path, "SELECT COUNT(*) FROM archive_docs")
    archive_docs = int(total_rows[0][0]) if total_rows else 0
    tier_counts: dict[str, int] = {"A": 0, "B": 0, "C": 0}
    for tier_value, tier_count in _sqlite_rows(
        paths.manifest_db_path,
        "SELECT signal_tier, COUNT(*) FROM archive_docs GROUP BY signal_tier",
    ):
        key = str(tier_value)
        if key in tier_counts:
            tier_counts[key] += int(tier_count)

    context_files = 0
    manual_files = 0
    if paths.context_dir.is_dir():
        for md in paths.context_dir.rglob("*.md"):
            rel_parts = md.relative_to(paths.context_dir).parts
            if rel_parts and rel_parts[0] == paths.manual_context_dir.name:
                manual_files += 1
            else:
                context_files += 1

    conflicts_path = paths.review_dir / "conflicts.md"
    unresolved_conflicts: int | None = None
    if conflicts_path.is_file():
        text = conflicts_path.read_text(encoding="utf-8", errors="replace")
        unresolved_conflicts = sum(1 for line in text.splitlines() if line.startswith("## "))

    exports: list[_Json] = []
    for name in _EXPORT_FILENAMES:
        export_path = paths.exports_dir / name
        if export_path.is_file():
            stat = export_path.stat()
            modified = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(
                timespec="seconds"
            )
            exports.append(
                {"name": name, "exists": True, "bytes": stat.st_size, "modified": modified}
            )
        else:
            exports.append({"name": name, "exists": False, "bytes": 0, "modified": None})

    return {
        "vault": str(paths.root),
        "initialized": initialized,
        "archive_docs": archive_docs,
        "tier_counts": tier_counts,
        "claims_count": _count_nonblank_lines(paths.claims_path),
        "context_files": context_files,
        "manual_context_files": manual_files,
        "unresolved_conflicts": unresolved_conflicts,
        "exports": exports,
    }


# ---------------------------------------------------------------------------
# Background pipeline job
# ---------------------------------------------------------------------------

_STAGE_LABELS: dict[str, str] = {
    "setup": "Preparing your vault folder",
    "triage": "Scanning your exports (read-only)",
    "ingest": "Organizing conversations into your archive",
    "tier": "Sorting everything by importance",
    "extract": "Local AI is reading your conversations",
    "synthesize": "Writing your context notes",
    "export": "Building CLAUDE.md, AGENTS.md and your context bundle",
}
_CPU_STAGES: tuple[str, ...] = ("setup", "triage", "ingest", "tier")
_LLM_STAGES: tuple[str, ...] = (*_CPU_STAGES, "extract", "synthesize", "export")


def _idle_state() -> _Json:
    return {
        "status": "idle",
        "job_id": None,
        "stage": None,
        "stage_label": "",
        "stage_index": 0,
        "stage_count": 0,
        "stages": [],
        "completed": 0,
        "total": 0,
        "label": "",
        "summary": {},
        "error": None,
        "vault": None,
        "started_at": None,
        "finished_at": None,
    }


class _JobManager:
    """Runs at most one pipeline job at a time and exposes a thread-safe live snapshot."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: _Json = _idle_state()
        self._stages: tuple[str, ...] = ()
        self._thread: threading.Thread | None = None

    def snapshot(self) -> _Json:
        with self._lock:
            return copy.deepcopy(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._state["status"] == "running")

    def start(self, request: _RunRequest) -> str:
        with self._lock:
            if self._state["status"] == "running":
                raise _ApiError(
                    HTTPStatus.CONFLICT,
                    "yourcontext is already organizing your files. Please wait for it to finish.",
                )
            job_id = secrets.token_hex(8)
            self._stages = _CPU_STAGES if request.skip_llm else _LLM_STAGES
            self._state = _idle_state()
            self._state.update(
                {
                    "status": "running",
                    "job_id": job_id,
                    "stage_count": len(self._stages),
                    "stages": [{"id": s, "label": _STAGE_LABELS[s]} for s in self._stages],
                    "vault": str(request.vault),
                    "started_at": _now_iso(),
                }
            )
            thread = threading.Thread(
                target=self._run,
                args=(request,),
                name=f"yourcontext-ui-job-{job_id}",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return job_id

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self._state.update(
                {
                    "stage": stage,
                    "stage_label": _STAGE_LABELS.get(stage, stage),
                    "stage_index": self._stages.index(stage) + 1,
                    "completed": 0,
                    "total": 0,
                    "label": "",
                }
            )

    def progress(self, completed: int, total: int, label: str) -> None:
        with self._lock:
            self._state.update(
                {
                    "completed": max(0, int(completed)),
                    "total": max(0, int(total)),
                    "label": _short_label(label),
                }
            )

    def _run(self, request: _RunRequest) -> None:
        try:
            summary = _run_pipeline(request, self)
        except Exception as exc:
            with self._lock:
                self._state.update(
                    {
                        "status": "error",
                        "error": _friendly_error(exc),
                        "finished_at": _now_iso(),
                    }
                )
            return
        with self._lock:
            self._state.update(
                {
                    "status": "done",
                    "stage": "done",
                    "stage_label": "All done",
                    "stage_index": len(self._stages),
                    "completed": 1,
                    "total": 1,
                    "label": "",
                    "summary": summary,
                    "finished_at": _now_iso(),
                }
            )


def _run_pipeline(request: _RunRequest, job: _JobManager) -> _Json:
    """Run init -> triage -> ingest -> tier (-> extract -> synthesize -> export)."""
    vault = request.vault
    paths = resolve_vault_paths(vault)

    job.set_stage("setup")
    created_vault = False
    if not paths.config_path.is_file():
        init_mode: RawMode = request.raw_mode or "hardlink"
        try:
            init_vault(vault, use_git=True, raw_mode=init_mode)
        except (OSError, subprocess.CalledProcessError):
            # Git missing or failing: the vault still works fine without version history.
            init_vault(vault, use_git=False, raw_mode=init_mode)
        created_vault = True

    job.set_stage("triage")
    triage_summary = run_triage(request.inputs, vault, on_progress=job.progress)
    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        write_triage_reports(manifest_db, vault, triage_summary)
    finally:
        manifest_db.close()

    job.set_stage("ingest")
    ingest_summary = run_ingest(
        vault,
        raw_mode=request.raw_mode,
        run_id=triage_summary.run_id,
        on_progress=job.progress,
    )

    job.set_stage("tier")
    tier_summary = run_tier(vault, on_progress=job.progress)

    summary: _Json = {
        "vault": str(paths.root),
        "created_vault": created_vault,
        "skipped_llm": request.skip_llm,
        "files_scanned": triage_summary.total_entries,
        "duplicates_skipped": triage_summary.duplicate_count,
        "total_bytes": triage_summary.total_bytes,
        "unique_bytes": triage_summary.unique_bytes,
        "warnings": triage_summary.warning_count,
        "archive_docs_written": ingest_summary.docs_written,
        "superseded": ingest_summary.superseded_count,
        "ingest_errors": ingest_summary.errors,
        "total_docs": tier_summary.total_docs,
        "tier_counts": {str(k): int(v) for k, v in tier_summary.tier_counts.items()},
        "model": None,
        "claims_extracted": None,
        "chunks_failed": None,
        "context_files_updated": None,
        "unresolved_conflicts": None,
        "exports": [],
    }
    if request.skip_llm:
        return summary

    job.set_stage("extract")
    extract_summary = run_extract(
        vault,
        tiers=request.tiers,
        limit=request.limit,
        base_url=request.base_url,
        model=request.model,
        on_progress=job.progress,
    )

    # A vault created by this very job has no human edits in `20_context/` to protect.
    job.set_stage("synthesize")
    synth_summary = run_synthesize(
        vault,
        allow_dirty=created_vault,
        use_llm=not request.no_synth_llm,
        base_url=request.base_url,
        model=request.model,
    )

    job.set_stage("export")
    export_results = run_export(vault, fmt="all")

    summary.update(
        {
            "model": extract_summary.model_id,
            "claims_extracted": extract_summary.claims_extracted,
            "chunks_failed": extract_summary.chunks_failed,
            "context_files_updated": synth_summary.files_updated,
            "unresolved_conflicts": synth_summary.unresolved_conflicts,
            "exports": _export_rows(export_results),
        }
    )
    return summary


def _export_rows(export_results: Sequence[ExportResult]) -> list[_Json]:
    return [
        {
            "name": res.output_path.name,
            "bytes": res.bytes_written,
            "budget_bytes": res.budget_bytes,
            "included": res.included_count,
            "overflow": res.overflow_count,
        }
        for res in export_results
    ]


# ---------------------------------------------------------------------------
# API route handlers
# ---------------------------------------------------------------------------


def _api_guides(app: LocalUiServer, req: _ApiRequest) -> _Response:
    guides = [
        {
            "id": guide.id,
            "name": guide.name,
            "export_url": guide.export_url,
            "output_hint": guide.output_hint,
            "steps": list(guide.steps),
            "tip": guide.tip,
        }
        for guide in PROVIDER_GUIDES
    ]
    return HTTPStatus.OK, {"guides": guides, "exports_folder_name": EXPORTS_FOLDER_NAME}


def _api_defaults(app: LocalUiServer, req: _ApiRequest) -> _Response:
    try:
        home = app.workspace_root or Path.home()
    except RuntimeError:
        home = Path.cwd()
    exports = home / EXPORTS_FOLDER_NAME
    exports_exists, exports_is_dir = _safe_exists(exports)
    return HTTPStatus.OK, {
        "vault": str(home / _DEFAULT_VAULT_NAME),
        "exports": str(exports),
        "exports_exists": exports_exists and exports_is_dir,
    }


def _api_detect(app: LocalUiServer, req: _ApiRequest) -> _Response:
    runners = [
        {
            "name": runner.name,
            "base_url": runner.base_url,
            "models": list(runner.models),
            "default_model": runner.default_model,
        }
        for runner in detect_local_runners()
    ]
    return HTTPStatus.OK, {"runners": runners}


def _api_browse(app: LocalUiServer, req: _ApiRequest) -> _Response:
    mode = _body_choice(req.body, "mode", ("folder", "files"), default="folder")
    kind = _body_choice(req.body, "kind", ("source", "vault"), default="source")
    default_title = "Choose your vault folder" if kind == "vault" else "Choose your exports"
    title = (_optional_str(req.body, "title", max_chars=200) or default_title)[:200]

    if not _PICKER_LOCK.acquire(blocking=False):
        raise _ApiError(
            HTTPStatus.CONFLICT,
            "A file chooser window is already open. Look for it behind your browser.",
        )
    try:
        if mode == "files":
            picked_files = [str(p) for p in pick_files(title=title)]
            return HTTPStatus.OK, {
                "mode": mode,
                "kind": kind,
                "path": picked_files[0] if picked_files else None,
                "paths": picked_files,
                "cancelled": not picked_files,
                "cloud_warning": None,
            }
        folder = pick_folder(title=title)
    finally:
        _PICKER_LOCK.release()

    cloud_warning: str | None = None
    if folder is not None and kind == "vault":
        cloud_warning = check_cloud_sync_path(folder)
    return HTTPStatus.OK, {
        "mode": mode,
        "kind": kind,
        "path": str(folder) if folder is not None else None,
        "paths": [str(folder)] if folder is not None else [],
        "cancelled": folder is None,
        "cloud_warning": cloud_warning,
    }


def _api_check_path(app: LocalUiServer, req: _ApiRequest) -> _Response:
    kind = _body_choice(req.body, "kind", ("source", "vault"), default="source")
    path = _to_path(_require_str(req.body, "path", field="folder"), field="folder")
    exists, is_dir = _safe_exists(path)
    absolute = path.absolute()
    cloud_warning = check_cloud_sync_path(absolute) if kind == "vault" else None
    vault_initialized = False
    if kind == "vault" and is_dir:
        with contextlib.suppress(OSError):
            vault_initialized = resolve_existing_vault_paths(path).config_path.is_file()
    return HTTPStatus.OK, {
        "path": str(absolute),
        "exists": exists,
        "is_dir": is_dir,
        "cloud_warning": cloud_warning,
        "vault_initialized": vault_initialized,
    }


def _api_open_folder(app: LocalUiServer, req: _ApiRequest) -> _Response:
    path = _to_path(_require_str(req.body, "path", field="folder"), field="folder")
    exists, _is_dir = _safe_exists(path)
    if not exists:
        raise _ApiError(HTTPStatus.NOT_FOUND, "That folder doesn't exist yet.")
    opened = open_in_file_manager(path)
    return HTTPStatus.OK, {"opened": opened, "path": str(path.absolute())}


def _optional_loopback_url(body: _Json) -> str | None:
    base_url = _optional_str(body, "base_url")
    if base_url is None:
        return None
    try:
        return validate_loopback_url(base_url)
    except LoopbackError as exc:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST,
            f"For your privacy, only AI running on this computer can be used: {exc}",
        ) from exc


def _parse_run_request(body: _Json) -> _RunRequest:
    raw_inputs = body.get("inputs")
    if isinstance(raw_inputs, str):
        raw_inputs = [raw_inputs]
    if not isinstance(raw_inputs, list) or not raw_inputs:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "Please choose your exports folder first.")
    if len(raw_inputs) > _MAX_INPUTS:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose at most {_MAX_INPUTS} items.")
    inputs: list[Path] = []
    for item in raw_inputs:
        if not isinstance(item, str):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Each export path must be text.")
        path = _to_path(item, field="exports folder")
        exists, _is_dir = _safe_exists(path)
        if not exists:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"Can't find your exports at: {path}")
        inputs.append(path)

    vault = _to_path(_require_str(body, "vault", field="vault folder"), field="vault folder")
    vault_exists, vault_is_dir = _safe_exists(vault)
    if vault_exists and not vault_is_dir:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST, f"The vault location is a file, not a folder: {vault}"
        )
    try:
        vault_resolved = vault.resolve()
        for path in inputs:
            input_resolved = path.resolve()
            if vault_resolved.is_relative_to(input_resolved) or input_resolved.is_relative_to(
                vault_resolved
            ):
                raise _ApiError(
                    HTTPStatus.BAD_REQUEST,
                    "Your exports and your vault need to be two separate folders "
                    "(one can't be inside the other).",
                )
    except OSError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Can't use that folder: {exc}") from exc

    base_url = _optional_loopback_url(body)

    raw_tiers = body.get("tiers")
    tiers: list[SignalTier] = []
    if raw_tiers is None:
        tiers = ["A", "B"]
    elif isinstance(raw_tiers, list):
        for item in raw_tiers:
            cleaned = item.strip().upper() if isinstance(item, str) else ""
            if cleaned not in _VALID_TIERS:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "Tiers must be A, B, and/or C.")
            tier: SignalTier = cleaned
            if tier not in tiers:
                tiers.append(tier)
    else:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "Tiers must be a list such as [\"A\", \"B\"].")
    if not tiers:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "Choose at least one tier (A, B, or C).")

    raw_limit = body.get("limit")
    limit: int | None = None
    if raw_limit is not None:
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Limit must be a whole number of 1 or more.")
        limit = raw_limit

    raw_mode_value = body.get("raw_mode")
    raw_mode: RawMode | None = None
    if raw_mode_value is not None:
        if not isinstance(raw_mode_value, str) or raw_mode_value not in _VALID_RAW_MODES:
            raise _ApiError(
                HTTPStatus.BAD_REQUEST, "raw_mode must be hardlink, copy, or reference."
            )
        raw_mode = raw_mode_value

    return _RunRequest(
        inputs=inputs,
        vault=vault,
        skip_llm=_body_bool(body, "skip_llm", default=False),
        base_url=base_url,
        model=_optional_str(body, "model", max_chars=256),
        tiers=tiers,
        limit=limit,
        no_synth_llm=_body_bool(body, "no_synth_llm", default=False),
        raw_mode=raw_mode,
    )


def _api_run(app: LocalUiServer, req: _ApiRequest) -> _Response:
    if app.jobs.is_running():
        raise _ApiError(
            HTTPStatus.CONFLICT,
            "yourcontext is already organizing your files. Please wait for it to finish.",
        )
    if _APPLY_LOCK.locked():
        raise _ApiError(
            HTTPStatus.CONFLICT,
            "yourcontext is rebuilding your exports from your review choices. Please wait.",
        )
    run_request = _parse_run_request(req.body)
    job_id = app.jobs.start(run_request)
    return HTTPStatus.ACCEPTED, {"job_id": job_id, "status": "running"}


def _api_job(app: LocalUiServer, req: _ApiRequest) -> _Response:
    return HTTPStatus.OK, app.jobs.snapshot()


def _api_status(app: LocalUiServer, req: _ApiRequest) -> _Response:
    vault = _to_path(_query_str(req, "vault", field="vault folder"), field="vault folder")
    try:
        return HTTPStatus.OK, _vault_status(vault)
    except OSError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Can't read that vault: {exc}") from exc


def _api_preview(app: LocalUiServer, req: _ApiRequest) -> _Response:
    filename = _query_str(req, "file", field="file")
    if filename not in PREVIEW_ALLOWLIST:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST,
            "Only CLAUDE.md, AGENTS.md, and context-bundle.md can be previewed.",
        )
    vault = _to_path(_query_str(req, "vault", field="vault folder"), field="vault folder")
    try:
        paths = resolve_existing_vault_paths(vault)
        exports_dir = paths.exports_dir.resolve()
        target = (paths.exports_dir / filename).resolve()
    except OSError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Can't read that vault: {exc}") from exc
    # Defense in depth: refuse symlinks or anything else that escapes `30_exports/`.
    if target.parent != exports_dir or target.name != filename:
        raise _ApiError(HTTPStatus.FORBIDDEN, "That file is outside the vault's exports.")
    if not target.is_file():
        raise _ApiError(
            HTTPStatus.NOT_FOUND,
            f"{filename} hasn't been created yet. It is built when Local AI is used.",
        )
    size = target.stat().st_size
    if size > _MAX_PREVIEW_BYTES:
        raise _ApiError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            f"{filename} is too large to preview here. Open the vault folder instead.",
        )
    content = target.read_text(encoding="utf-8", errors="replace")
    return HTTPStatus.OK, {"file": filename, "content": content, "bytes": size}


def _api_llm_guides(app: LocalUiServer, req: _ApiRequest) -> _Response:
    guides = [
        {
            "id": guide.id,
            "name": guide.name,
            "download_url": guide.download_url,
            "best_for": guide.best_for,
            "default_url": guide.default_url,
            "steps": list(guide.steps),
            "tip": guide.tip,
        }
        for guide in LLM_SETUP_GUIDES
    ]
    models = [
        {
            "tier_label": rec.tier_label,
            "memory_hint": rec.memory_hint,
            "model_name": rec.model_name,
            "lm_studio_search": rec.lm_studio_search,
            "ollama_command": rec.ollama_command,
            "context_tokens": rec.context_tokens,
            "notes": rec.notes,
        }
        for rec in MODEL_RECOMMENDATIONS
    ]
    return HTTPStatus.OK, {"guides": guides, "models": models}


# -- Review & Resolve ------------------------------------------------------------


@contextlib.contextmanager
def _review_errors() -> Iterator[None]:
    """Map expected review-layer failures to friendly 400 responses."""
    try:
        yield
    except ReviewError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
    except OSError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, _friendly_error(exc)) from exc


def _review_vault(raw: str) -> Path:
    vault = _to_path(raw, field="vault folder")
    try:
        initialized = resolve_existing_vault_paths(vault).config_path.is_file()
    except (OSError, ValueError) as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Can't read that vault: {exc}") from exc
    if not initialized:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST,
            "There's no yourcontext vault in that folder yet. Organize your exports first.",
        )
    return vault


def _body_vault(body: _Json) -> Path:
    key = "vault" if "vault" in body else "vault_dir"
    return _review_vault(_require_str(body, key, field="vault folder"))


def _body_str_list(body: _Json, key: str, *, required: bool, what: str) -> list[str] | None:
    value = body.get(key)
    if value is None:
        if required:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose at least one {what}.")
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"'{key}' must be a list of text values.")
    if len(value) > _MAX_REVIEW_IDS:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"Please choose at most {_MAX_REVIEW_IDS} items.")
    return [str(v) for v in value]


def _review_ok(vault: Path) -> _Response:
    with _review_errors():
        review = load_review_state(vault)
    return HTTPStatus.OK, {"ok": True, "review": review}


def _api_review(app: LocalUiServer, req: _ApiRequest) -> _Response:
    vault = _review_vault(_query_str(req, "vault", field="vault folder"))
    with _review_errors():
        review = load_review_state(vault)
    return HTTPStatus.OK, review


def _api_review_resolve(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_vault(body)
    conflict_id = _require_str(body, "conflict_id", field="conflict")
    winners = _body_str_list(body, "winner_claim_ids", required=False, what="fact to keep")
    override = _optional_str(body, "override_statement", max_chars=_MAX_RULE_CHARS)
    note = _optional_str(body, "note", max_chars=_MAX_NOTE_CHARS) or ""
    with _review_errors():
        resolve_conflict(
            vault,
            conflict_id=conflict_id,
            winner_claim_ids=winners,
            override_statement=override,
            note=note,
        )
    return _review_ok(vault)


def _api_review_reject(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_vault(body)
    claim_id = _require_str(body, "claim_id", field="fact")
    reason = _optional_str(body, "reason", max_chars=_MAX_NOTE_CHARS) or ""
    with _review_errors():
        reject_claim(vault, claim_id=claim_id, reason=reason)
    return _review_ok(vault)


def _api_review_promote(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_vault(body)
    claim_id = _require_str(body, "claim_id", field="fact")
    with _review_errors():
        promote_claim(vault, claim_id=claim_id)
    return _review_ok(vault)


def _api_review_alias(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_vault(body)
    canonical = _require_str(body, "canonical", field="name to keep")
    aliases = _body_str_list(body, "aliases", required=True, what="alias") or []
    with _review_errors():
        accept_alias(vault, canonical=canonical, aliases=aliases)
    return _review_ok(vault)


def _api_review_apply(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_vault(body)
    no_synth_llm = _body_bool(body, "no_synth_llm", default=False)
    base_url = _optional_loopback_url(body)
    model = _optional_str(body, "model", max_chars=256)
    if app.jobs.is_running():
        raise _ApiError(
            HTTPStatus.CONFLICT,
            "yourcontext is still organizing your files. Apply your changes when it finishes.",
        )
    if not _APPLY_LOCK.acquire(blocking=False):
        raise _ApiError(
            HTTPStatus.CONFLICT, "yourcontext is already rebuilding your exports. Please wait."
        )
    try:
        # The human review choices just written to 20_context/*.yaml are exactly the
        # "dirty" edits synthesis must read, so the Git cleanliness guard is skipped here.
        synth = run_synthesize(
            vault,
            allow_dirty=True,
            use_llm=not no_synth_llm,
            base_url=base_url,
            model=model,
        )
        export_results = run_export(vault, fmt="all")
    finally:
        _APPLY_LOCK.release()
    with _review_errors():
        review = load_review_state(vault)
    return HTTPStatus.OK, {
        "ok": True,
        "unresolved_conflicts": synth.unresolved_conflicts,
        "files_updated": synth.files_updated,
        "exports": _export_rows(export_results),
        "review": review,
    }


# -- Memory Workspace (Instant Search, Profile, Zero-Leak MCP) -------------------


def _coarsen_month(date_str: str | None) -> str:
    match = re.match(r"[0-9]{4}-(?:0[1-9]|1[0-2])\b", (date_str or "").strip())
    return match[0] if match else "unknown"


def _share_heading(handle: str, layer: str, tier: str, month: str) -> str:
    return f"### [{handle}] (layer={layer}, tier={tier}, date={month})"


def _workspace_vault(raw: str) -> Path:
    vault = _to_path(raw, field="vault folder")
    if not vault.is_dir():
        raise _ApiError(
            HTTPStatus.BAD_REQUEST,
            "That vault folder does not exist yet. Organize your exports first.",
        )
    paths = resolve_existing_vault_paths(vault)
    has_vault_content = (
        paths.config_path.is_file()
        or paths.archive_dir.is_dir()
        or paths.context_dir.is_dir()
    )
    if not has_vault_content:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST,
            "There's no yourcontext vault in that folder yet. Organize your exports first.",
        )
    return vault


def _body_workspace_vault(body: _Json) -> Path:
    raw = body.get("vault_dir")
    if not isinstance(raw, str) or not raw.strip():
        raw = body.get("vault")
    if not isinstance(raw, str) or not raw.strip():
        raise _ApiError(HTTPStatus.BAD_REQUEST, "Please choose a vault folder.")
    return _workspace_vault(raw)


def _body_query_tiers(body: _Json) -> list[SignalTier]:
    raw = body.get("tiers")
    if raw is None:
        return ["A", "B"]
    if not isinstance(raw, list) or not raw:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "'tiers' must be a non-empty list of A, B, or C.")
    tiers: list[SignalTier] = []
    for item in raw:
        if not isinstance(item, str) or item.upper() not in _VALID_TIERS:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Each tier must be 'A', 'B', or 'C'.")
        tier = cast(SignalTier, item.upper())
        if tier not in tiers:
            tiers.append(tier)
    return tiers


def _body_query_limit(body: _Json, *, default: int = 12, max_value: int = 50) -> int:
    raw = body.get("limit", default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _ApiError(HTTPStatus.BAD_REQUEST, "'limit' must be an integer.")
    if raw < 1 or raw > max_value:
        raise _ApiError(
            HTTPStatus.BAD_REQUEST, f"'limit' must be between 1 and {max_value}."
        )
    return raw


def _matching_questions(
    idx: SearchIndex, hits: Sequence[FastSearchHit], query: str
) -> dict[int, str]:
    """Keep the matching question when document deduplication selects its answer."""
    answers = [h.unit_rowid for h in hits if h.role in ("Assistant", "Model")]
    if not answers:
        return {}
    expression = _build_fts5_query(query, strip_stopwords=True)
    if not expression:
        return {}
    placeholders = ",".join("?" for _ in answers)
    rows = idx._get_conn(readonly=True).execute(
        f"""
        SELECT a.unit_rowid, snippet(units_fts, 1, '', '', '...', 24)
        FROM indexed_units AS a
        JOIN indexed_units AS q ON q.relpath = a.relpath AND q.doc_id = a.doc_id
            AND q.unit_idx = a.unit_idx - 1
        JOIN units_fts ON units_fts.rowid = q.unit_rowid
        WHERE a.unit_rowid IN ({placeholders}) AND q.role IN ('Human', 'User')
            AND units_fts MATCH ?
        """,
        (*answers, f"processed_text : ({expression})"),
    )
    return dict(rows)


def _api_query(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_workspace_vault(body)
    query_text = _require_str(body, "query", field="search query").strip()
    limit = _body_query_limit(body, default=12, max_value=50)
    tiers = _body_query_tiers(body)
    hybrid = _body_bool(body, "hybrid", default=False)
    base_url = _optional_loopback_url(body)
    model = _optional_str(body, "model", max_chars=256)

    with SearchIndex(vault) as idx:
        idx.sync()
        t0 = time.perf_counter()
        if hybrid:
            raw_hits = idx.search_hybrid(
                query_text,
                base_url=base_url,
                model=model,
                limit=limit,
                tiers=tiers,
            )
        else:
            raw_hits = idx.search_fast(query_text, limit=limit, tiers=tiers)
        questions = _matching_questions(idx, raw_hits, query_text)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    firewall = PrivacyFirewall.for_vault(vault)
    redaction_totals: dict[str, int] = {
        "paths": 0,
        "emails": 0,
        "phones": 0,
        "secrets": 0,
        "url_queries": 0,
        "usernames": 0,
        "extra_terms": 0,
        "alias_hits": 0,
    }
    hits_out: list[_Json] = []
    brief_sections: list[str] = []

    for i, hit in enumerate(raw_hits, start=1):
        handle = f"HIT-{i:03d}"
        question = questions.get(hit.unit_rowid)
        snippet = f"{question}\n{hit.snippet}" if question else hit.snippet
        snippet_fw = firewall.scrub(snippet, max_bytes=2048)
        month = _coarsen_month(hit.updated_at)

        for key, count in snippet_fw.redaction_counts.items():
            redaction_totals[key] = redaction_totals.get(key, 0) + count
        redaction_totals["alias_hits"] += snippet_fw.alias_hits

        hits_out.append(
            {
                "handle": handle,
                "title": f"[{handle}]",
                "layer": hit.layer,
                "tier": hit.tier,
                "month": month,
                "score": round(hit.score, 4),
                "snippet": snippet_fw.scrubbed_text,
            }
        )
        heading = _share_heading(handle, hit.layer, hit.tier, month)
        brief_sections.append(f"{heading}\n{snippet_fw.scrubbed_text}")

    if brief_sections:
        raw_brief = (
            f"# Share-Safe Search Brief\n\n"
            f"- Matches: {len(hits_out)}\n\n"
            + "\n\n".join(brief_sections)
            + "\n"
        )
    else:
        raw_brief = "# Share-Safe Search Brief\n\n_No matching results._\n"

    brief_fw = firewall.scrub(raw_brief, max_bytes=16384)
    return HTTPStatus.OK, {
        "elapsed_ms": round(elapsed_ms, 2),
        "hits": hits_out,
        "share_safe_brief": brief_fw.scrubbed_text,
        "redactions": redaction_totals,
    }


def _scrub_domain_signal(sig: DomainSignal, firewall: PrivacyFirewall) -> _Json:
    name_fw = firewall.scrub(sig.name, max_bytes=256)
    subs = [firewall.scrub(sub, max_bytes=256).scrubbed_text for sub in sig.sub_signals]
    return {
        "name": name_fw.scrubbed_text,
        "bucket": sig.bucket,
        "score": sig.score,
        "evidence_docs": sig.evidence_docs,
        "distinct_months": sig.distinct_months,
        "active_span": sig.active_span,
        "momentum": sig.momentum,
        "sub_signals": subs,
        "citations": list(sig.citations),
    }


def _api_profile(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_workspace_vault(body)
    use_local_llm = _body_bool(body, "use_local_llm", default=False)
    opts = ProfileOptions(use_local_llm=use_local_llm)
    result = build_profile(vault, options=opts, write_outputs=True)

    firewall = PrivacyFirewall.for_vault(vault)
    md_fw = firewall.scrub(result.share_safe_markdown, max_bytes=opts.max_share_safe_bytes)
    bullets = [firewall.scrub(b, max_bytes=512).scrubbed_text for b in result.snapshot_bullets]

    redaction_counts = dict(result.redaction_counts)
    for key, count in md_fw.redaction_counts.items():
        redaction_counts[key] = redaction_counts.get(key, 0) + count

    return HTTPStatus.OK, {
        "generated_at": result.generated_at[:7],
        "docs_scanned": result.docs_scanned,
        "claims_scanned": result.claims_scanned,
        "snapshot_bullets": bullets,
        "core_expertise": [_scrub_domain_signal(s, firewall) for s in result.core_expertise],
        "working_competence": [
            _scrub_domain_signal(s, firewall) for s in result.working_competence
        ],
        "active_interests": [_scrub_domain_signal(s, firewall) for s in result.active_interests],
        "emerging_spikes": [_scrub_domain_signal(s, firewall) for s in result.emerging_spikes],
        "excluded_noise_summary": result.excluded_noise_summary,
        "share_safe_markdown": md_fw.scrubbed_text,
        "redaction_counts": redaction_counts,
    }


def _api_mcp_config(app: LocalUiServer, req: _ApiRequest) -> _Response:
    vault = _workspace_vault(_query_str(req, "vault_dir", field="vault folder"))
    alias_count = len(AliasMap.load(vault))

    paths = resolve_existing_vault_paths(vault)
    audit_path = paths.meta_dir / MCP_AUDIT_FILENAME
    audit_calls = 0
    audit_bytes_out = 0
    if audit_path.is_file():
        with audit_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                cleaned = line.strip()
                if not cleaned:
                    continue
                try:
                    rec = json.loads(cleaned)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    audit_calls += 1
                    raw_bytes = rec.get("bytes_out")
                    if isinstance(raw_bytes, int) and not isinstance(raw_bytes, bool):
                        audit_bytes_out += raw_bytes

    return HTTPStatus.OK, {
        "config": generate_client_config(vault),
        "alias_count": alias_count,
        "audit_calls": audit_calls,
        "audit_bytes_out": audit_bytes_out,
    }


_BRIEF_WORD_RE = re.compile(r"\w+")
_CONTEXT_COMMENT_RE = re.compile(r"<!--\s*yourcontext:.*?-->", re.IGNORECASE | re.DOTALL)
_CONTEXT_TITLE_RE = re.compile(r"^ {0,3}#[ \t]+.*$", re.MULTILINE)


def _body_brief_max_bytes(body: _Json, *, default: int = 12000) -> int:
    raw = body.get("max_bytes", default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _ApiError(HTTPStatus.BAD_REQUEST, "'max_bytes' must be an integer.")
    if raw < 256 or raw > 65536:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "'max_bytes' must be between 256 and 65536.")
    return raw


def _api_brief(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_workspace_vault(body)
    topic = _require_str(body, "topic", field="topic").strip()
    max_bytes = _body_brief_max_bytes(body, default=12000)
    hybrid = _body_bool(body, "hybrid", default=False)
    base_url = _optional_loopback_url(body)
    model = _optional_str(body, "model", max_chars=256)

    with SearchIndex(vault) as idx:
        idx.sync()
        # Curated context is matched against bodies below. Index search also matches titles.
        layers = ("archive", "claims")
        if hybrid:
            hits = idx.search_hybrid(
                topic,
                layers=layers,
                base_url=base_url,
                model=model,
                limit=12,
            )
        else:
            hits = idx.search_fast(topic, layers=layers, limit=12)

    paths = resolve_existing_vault_paths(vault)
    context_sections: list[str] = []
    tokens = set(_BRIEF_WORD_RE.findall(topic.casefold()))
    if paths.context_dir.is_dir() and tokens:
        scored: list[tuple[int, str, str]] = []
        for md_path in sorted(paths.context_dir.rglob("*.md")):
            if not md_path.is_file():
                continue
            raw_text = md_path.read_text(encoding="utf-8", errors="replace")
            try:
                meta, body_text = parse_frontmatter_doc(raw_text)
            except yaml.YAMLError:
                # Never fall back to sharing an unparsed header.
                continue
            content = _CONTEXT_COMMENT_RE.sub(" ", body_text).strip()
            score = len(tokens.intersection(_BRIEF_WORD_RE.findall(content.casefold())))
            if not score:
                continue
            # The index can use an H1 as the document title. Match it but don't share it.
            content = _CONTEXT_TITLE_RE.sub("", content).strip()
            if not content:
                continue
            excerpt = content[:1500].rstrip()
            if len(content) > 1500:
                excerpt += "\n..."
            month = _coarsen_month(str(meta.get("updated_at", "")))
            scored.append((score, month, excerpt))
        scored.sort(key=lambda item: -item[0])
        for idx_num, (_score, month, excerpt) in enumerate(scored[:5], start=1):
            heading = _share_heading(f"CTX-{idx_num:03d}", "context", "A", month)
            context_sections.append(f"{heading}\n{excerpt}")

    parts: list[str] = [f"# Portable AI Brief: {topic}", ""]
    if context_sections:
        parts.append("## Curated Context")
        parts.append("")
        parts.extend(section + "\n" for section in context_sections)

    if hits:
        parts.append("## Vault Search Highlights")
        parts.append("")
        for idx_num, hit in enumerate(hits, start=1):
            month = _coarsen_month(hit.updated_at)
            heading = _share_heading(f"HIT-{idx_num:03d}", hit.layer, hit.tier, month)
            parts.append(f"{heading}\n{hit.snippet}\n")

    if not context_sections and not hits:
        parts.append("_No matching context or archive hits found for this topic._")

    raw_markdown = "\n".join(parts).strip() + "\n"
    firewall = PrivacyFirewall.for_vault(vault)
    fw_result = firewall.scrub(raw_markdown, max_bytes=max_bytes)

    return HTTPStatus.OK, {
        "brief": fw_result.scrubbed_text,
        "brief_markdown": fw_result.scrubbed_text,
        "bytes_out": fw_result.bytes_out,
        "redactions": fw_result.redaction_counts,
        "alias_hits": fw_result.alias_hits,
        "hits_count": len(hits),
    }


def _api_aliases_get(app: LocalUiServer, req: _ApiRequest) -> _Response:
    vault = _workspace_vault(_query_str(req, "vault_dir", field="vault folder"))
    alias_map = AliasMap.load(vault)
    return HTTPStatus.OK, {"aliases": alias_map.entries}


def _api_aliases_post(app: LocalUiServer, req: _ApiRequest) -> _Response:
    body = req.body
    vault = _body_workspace_vault(body)
    term = _require_str(body, "term", field="term").strip()
    category = _optional_str(body, "category", max_chars=64) or "ENTITY"
    alias_map = AliasMap.load(vault)
    try:
        pseudonym = alias_map.add_alias(term, category=category)
    except ValueError as exc:
        raise _ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
    alias_map.save(vault)
    return HTTPStatus.OK, {
        "term": term,
        "pseudonym": pseudonym,
        "aliases": alias_map.entries,
    }


_ROUTES: dict[tuple[str, str], Callable[[LocalUiServer, _ApiRequest], _Response]] = {
    ("GET", "/api/guides"): _api_guides,
    ("GET", "/api/defaults"): _api_defaults,
    ("GET", "/api/detect"): _api_detect,
    ("POST", "/api/browse"): _api_browse,
    ("POST", "/api/check-path"): _api_check_path,
    ("POST", "/api/open-folder"): _api_open_folder,
    ("POST", "/api/run"): _api_run,
    ("GET", "/api/job"): _api_job,
    ("GET", "/api/status"): _api_status,
    ("GET", "/api/preview"): _api_preview,
    ("GET", "/api/llm-guides"): _api_llm_guides,
    ("GET", "/api/review"): _api_review,
    ("GET", "/api/review/summary"): _api_review,
    ("POST", "/api/review/resolve"): _api_review_resolve,
    ("POST", "/api/review/reject"): _api_review_reject,
    ("POST", "/api/review/promote"): _api_review_promote,
    ("POST", "/api/review/alias"): _api_review_alias,
    ("POST", "/api/review/apply"): _api_review_apply,
    ("POST", "/api/query"): _api_query,
    ("POST", "/api/profile"): _api_profile,
    ("GET", "/api/mcp-config"): _api_mcp_config,
    ("POST", "/api/brief"): _api_brief,
    ("GET", "/api/aliases"): _api_aliases_get,
    ("POST", "/api/aliases"): _api_aliases_post,
}


# ---------------------------------------------------------------------------
# HTTP server plumbing
# ---------------------------------------------------------------------------


class _UiHTTPServer(ThreadingHTTPServer):
    """Loopback-only threading HTTP server bound to a single owning `LocalUiServer`."""

    # SO_REUSEADDR on Windows would let another process hijack the port; never use it.
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port: int, app: LocalUiServer) -> None:
        self.app = app
        super().__init__((LOOPBACK_HOST, port), _UiRequestHandler)

    def server_bind(self) -> None:
        exclusive: Any = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        # Skip HTTPServer.server_bind's reverse-DNS `getfqdn()` lookup (slow on some hosts).
        socketserver.TCPServer.server_bind(self)
        self.server_name = LOOPBACK_HOST
        self.server_port = int(self.socket.getsockname()[1])


class _UiRequestHandler(BaseHTTPRequestHandler):
    server_version = "yourcontext-ui"
    sys_version = ""
    timeout = 60

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, format: str, *args: Any) -> None:
        # Keep the terminal quiet and never echo local paths from query strings.
        return

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    # -- security guards -------------------------------------------------------

    @property
    def _app(self) -> LocalUiServer:
        return cast(_UiHTTPServer, self.server).app

    def _single_header(self, name: str) -> str | None:
        values = self.headers.get_all(name)
        if not values:
            return None
        if len(values) > 1:
            raise _ApiError(HTTPStatus.FORBIDDEN, f"Duplicate {name} header.")
        return str(values[0]).strip()

    def _port_matches(self, match: re.Match[str]) -> bool:
        port_text = match.group("port")
        port = int(port_text) if port_text else 80
        return port == self._app.port

    def _check_host(self) -> None:
        host = self._single_header("Host")
        match = _HOST_RE.match(host) if host else None
        if match is None or not self._port_matches(match):
            raise _ApiError(HTTPStatus.FORBIDDEN, "Forbidden: non-loopback Host header.")

    def _check_api_guards(self) -> None:
        origin = self._single_header("Origin")
        if origin is not None:
            match = _ORIGIN_RE.match(origin)
            if match is None or not self._port_matches(match):
                raise _ApiError(HTTPStatus.FORBIDDEN, "Forbidden: non-loopback Origin.")
        provided = self._single_header(TOKEN_HEADER) or ""
        expected = self._app.auth_token
        if not secrets.compare_digest(
            provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")
        ):
            raise _ApiError(HTTPStatus.FORBIDDEN, "Forbidden: missing or invalid token.")

    def _read_json_body(self) -> _Json:
        if self.headers.get_content_type() != "application/json":
            raise _ApiError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Requests must be sent as application/json."
            )
        length_text = self.headers.get("Content-Length")
        if length_text is None:
            return {}
        try:
            length = int(length_text)
        except ValueError as exc:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.") from exc
        if length < 0:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.")
        if length > _MAX_BODY_BYTES:
            raise _ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON.") from exc
        if not isinstance(data, dict):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Request body must be a JSON object.")
        return cast(_Json, data)

    # -- dispatch ----------------------------------------------------------------

    def _dispatch(self, method: str) -> None:
        try:
            status, payload, is_index = self._route(method)
        except _ApiError as err:
            status, payload, is_index = err.status, {"error": err.message}, False
        except Exception as exc:  # never leak a traceback page; keep the server alive
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            payload = {"error": _friendly_error(exc)}
            is_index = False
        try:
            if is_index:
                self._send_index()
            else:
                self._send_json(status, payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _route(self, method: str) -> tuple[int, _Json, bool]:
        self._check_host()
        parsed = urlsplit(self.path)
        route = parsed.path
        if route.startswith("/api/"):
            self._check_api_guards()
            handler = _ROUTES.get((method, route))
            if handler is None:
                if any(path == route for _m, path in _ROUTES):
                    raise _ApiError(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed.")
                raise _ApiError(HTTPStatus.NOT_FOUND, "Not found.")
            query = parse_qs(parsed.query, keep_blank_values=True)
            body = self._read_json_body() if method == "POST" else {}
            status, payload = handler(self._app, _ApiRequest(query=query, body=body))
            return status, payload, False
        if method == "GET" and route in {"/", "/index.html"}:
            return HTTPStatus.OK, {}, True
        raise _ApiError(HTTPStatus.NOT_FOUND, "Not found.")

    # -- responses -----------------------------------------------------------------

    def _send_security_headers(self) -> None:
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _send_json(self, status: int, payload: _Json) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_index(self) -> None:
        body = self._app.render_index().encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)


class LocalUiServer:
    """Loopback-only (127.0.0.1) local web UI server with a per-launch auth token."""

    def __init__(self, *, port: int = 0, workspace_root: Path | None = None) -> None:
        if not 0 <= port <= 65535:
            raise ValueError(f"Port must be between 0 and 65535, got {port}.")
        self.workspace_root = workspace_root
        self._auth_token = secrets.token_urlsafe(32)
        self._index_template = _load_index_template()
        self.jobs = _JobManager()
        self._httpd = _UiHTTPServer(port, self)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False

    @property
    def port(self) -> int:
        return self._httpd.server_port

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.port}"

    @property
    def auth_token(self) -> str:
        return self._auth_token

    base_url = url
    token = auth_token

    def render_index(self) -> str:
        return self._index_template.replace(TOKEN_PLACEHOLDER, self._auth_token)

    def start(self) -> None:
        """Serve requests on a background daemon thread (no-op if already started)."""
        with self._lock:
            if self._closed:
                raise RuntimeError("This LocalUiServer has been stopped; create a new one.")
            if self._thread is not None:
                return
            thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="yourcontext-ui-server",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def stop(self) -> None:
        """Shut the server down and release the port (safe to call more than once)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            self._thread = None
        if thread is not None:
            self._httpd.shutdown()
            thread.join(timeout=5.0)
        self._httpd.server_close()

    def __enter__(self) -> LocalUiServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()


def launch_ui(*, port: int = 0, open_browser: bool = True) -> None:
    """Start the local UI, optionally open the browser, and block until Ctrl+C."""
    server = LocalUiServer(port=port)
    server.start()
    try:
        print(f"yourcontext UI is running at {server.url}", flush=True)
        print(
            "100% local: listening on 127.0.0.1 only - nothing leaves your device.",
            flush=True,
        )
        print("Press Ctrl+C to stop.", flush=True)
        if open_browser:
            webbrowser.open(server.url)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping yourcontext UI...", flush=True)
    finally:
        server.stop()
