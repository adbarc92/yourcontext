"""Self-contained, fully offline end-to-end demo of the yourcontext Stage 0-4 pipeline.

The demo writes realistic *synthetic* inputs (no real user data), initializes a fresh vault,
and runs every stage. Stage 3a extraction talks to a tiny in-process loopback HTTP stub that
mimics an OpenAI-compatible server, so no external LLM is required.
"""

from __future__ import annotations

import json
import re
import threading
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from yourcontext.db import ManifestDB
from yourcontext.export import run_export
from yourcontext.extract import run_extract
from yourcontext.index import SearchIndex
from yourcontext.ingest import run_ingest
from yourcontext.models import SignalTier
from yourcontext.reports import write_triage_reports
from yourcontext.safe_pull import SafePullEngine
from yourcontext.synthesize import run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault

DEMO_MODEL_ID = "yourcontext-demo-stub"

StageCallback = Callable[[str], None]


@dataclass(frozen=True)
class DemoSummary:
    """Paths and counts produced by `run_demo`."""

    vault_dir: Path
    sample_inputs_dir: Path
    archive_docs: int
    tier_counts: dict[SignalTier, int]
    claims_count: int
    context_files: int
    unresolved_conflicts: int
    exports_written: list[Path]
    indexed_units: int = 0
    indexed_atoms: int = 0
    safe_pull_work_hits: int = 0
    safe_pull_withheld: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Synthetic sample inputs
# ---------------------------------------------------------------------------

_CONVERSATIONS: list[dict[str, Any]] = [
    {
        "uuid": "demo-conv-atlas-001",
        "name": "Project Atlas API design",
        "created_at": "2026-03-02T09:15:00Z",
        "updated_at": "2026-03-02T09:42:00Z",
        "chat_messages": [
            {
                "sender": "human",
                "created_at": "2026-03-02T09:15:00Z",
                "text": (
                    "I'm starting Project Atlas, an internal inventory API. I want FastAPI "
                    "with PostgreSQL, and I'd like to keep the schema migrations in Alembic. "
                    "Can you sketch the module layout?"
                ),
            },
            {
                "sender": "assistant",
                "created_at": "2026-03-02T09:16:00Z",
                "text": (
                    "Sure. For Project Atlas I'd suggest `atlas/api`, `atlas/db`, and "
                    "`atlas/services`, with Alembic migrations under `migrations/` and "
                    "Pydantic models shared between the API and service layers."
                ),
            },
            {
                "sender": "human",
                "created_at": "2026-03-02T09:40:00Z",
                "text": (
                    "Great. Decision: Project Atlas will deploy as a single container on "
                    "Fly.io for now. Keep answers concise and show the code first."
                ),
            },
        ],
    },
    {
        "uuid": "demo-conv-writing-002",
        "name": "Blog post editing preferences",
        "created_at": "2026-04-11T18:05:00Z",
        "updated_at": "2026-04-11T18:30:00Z",
        "chat_messages": [
            {
                "sender": "human",
                "created_at": "2026-04-11T18:05:00Z",
                "text": (
                    "Please edit my blog draft. I write in British English, so keep "
                    "spellings like 'organise' and 'colour'. Keep my tone conversational "
                    "and avoid corporate buzzwords."
                ),
            },
            {
                "sender": "assistant",
                "created_at": "2026-04-11T18:06:00Z",
                "text": (
                    "Understood. I'll keep British spelling, a conversational tone, and "
                    "plain wording. Here is the edited introduction with tracked changes."
                ),
            },
        ],
    },
]

_PROJECTS: list[dict[str, Any]] = [
    {
        "uuid": "demo-proj-atlas",
        "name": "Project Atlas",
        "created_at": "2026-03-01T12:00:00Z",
        "updated_at": "2026-03-05T12:00:00Z",
        "description": (
            "Internal inventory API built with FastAPI and PostgreSQL. Migrations are "
            "managed with Alembic and the service deploys to Fly.io."
        ),
        "prompt_template": "You are helping build Project Atlas. Prefer typed Python.",
        "docs": [],
    }
]

_MEMORIES: list[dict[str, Any]] = [
    {
        "id": "demo-mem-001",
        "title": "Working style",
        "created_at": "2026-02-20T08:00:00Z",
        "text": (
            "The user prefers concise answers with code first, uses uv for Python "
            "projects, and writes in British English."
        ),
    }
]

_CLAUDE_MD = """# Personal coding rules

- Use uv for Python dependency and virtualenv management.
- Run ruff and mypy --strict before every commit.
- Prefer small, typed, well-tested functions over clever one-liners.
"""

_PREFS_MD = """# Preferences

- Keep answers concise; show the code first, then a short explanation.
- Write in British English.
"""

_SESSION_RECORDS: list[dict[str, Any]] = [
    {
        "type": "user",
        "sessionId": "demo-session-atlas",
        "timestamp": "2026-03-03T10:00:00Z",
        "message": {
            "role": "user",
            "content": (
                "Add a /health endpoint to Project Atlas and wire it into the FastAPI app. "
                "Use uv to add any new dependencies and run ruff and mypy afterwards."
            ),
        },
    },
    {
        "type": "assistant",
        "sessionId": "demo-session-atlas",
        "timestamp": "2026-03-03T10:01:00Z",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Added `atlas/api/health.py` with a typed /health route, registered "
                        "it in the FastAPI router, and ran ruff and mypy --strict: all clean."
                    ),
                }
            ],
        },
    },
]

_LOOSE_NOTE = """# Reading list and ideas

Notes to self, April 2026.

- Project Atlas: look into PostgreSQL row-level security for multi-tenant inventory.
- Try the new Alembic autogenerate hooks before the next schema change.
- Blog idea: why I switched every Python project to uv.
"""

_SENSITIVE_SAMPLE_NOTE = """# Personal household checklist (synthetic)

- Doctor appointment scheduled for next Tuesday to review blood pressure prescription.
- Monthly mortgage payment and tax return filing reminder for April 2026.
"""


def _write_sample_inputs(inputs_dir: Path) -> None:
    inputs_dir.mkdir(parents=True, exist_ok=True)

    export_zip = inputs_dir / "claude-export-2026-04.zip"
    with zipfile.ZipFile(export_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", json.dumps(_CONVERSATIONS, indent=2))
        zf.writestr("projects.json", json.dumps(_PROJECTS, indent=2))
        zf.writestr("memories.json", json.dumps(_MEMORIES, indent=2))

    claude_dir = inputs_dir / ".claude"
    (claude_dir / "memory").mkdir(parents=True, exist_ok=True)
    session_dir = claude_dir / "projects" / "atlas"
    session_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "CLAUDE.md").write_text(_CLAUDE_MD, encoding="utf-8")
    (claude_dir / "memory" / "prefs.md").write_text(_PREFS_MD, encoding="utf-8")
    (session_dir / "session.jsonl").write_text(
        "".join(json.dumps(rec) + "\n" for rec in _SESSION_RECORDS),
        encoding="utf-8",
    )

    notes_dir = inputs_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "reading-list.md").write_text(_LOOSE_NOTE, encoding="utf-8")
    (notes_dir / "personal-checklist.md").write_text(_SENSITIVE_SAMPLE_NOTE, encoding="utf-8")


# ---------------------------------------------------------------------------
# Offline loopback LLM stub
# ---------------------------------------------------------------------------

# (trigger regex, claim) pairs: the stub "extracts" a claim when its trigger appears in a chunk
_CLAIM_RULES: tuple[tuple[re.Pattern[str], dict[str, Any]], ...] = (
    (
        re.compile(r"\buv\b", re.IGNORECASE),
        {
            "subject": "Preferences",
            "subject_kind": "preferences",
            "kind": "rule",
            "statement": "Use uv for Python dependency and virtualenv management.",
            "entities": ["uv", "Python"],
            "confidence": 0.93,
            "evidence_quote": "Use uv for Python dependency and virtualenv management.",
        },
    ),
    (
        re.compile(r"\bruff\b.*\bmypy\b", re.IGNORECASE | re.DOTALL),
        {
            "subject": "Preferences",
            "subject_kind": "preferences",
            "kind": "workflow",
            "statement": "Run ruff and mypy --strict before every commit.",
            "entities": ["ruff", "mypy"],
            "confidence": 0.9,
            "evidence_quote": "Run ruff and mypy --strict before every commit.",
        },
    ),
    (
        re.compile(r"\bconcise\b", re.IGNORECASE),
        {
            "subject": "Preferences",
            "subject_kind": "preferences",
            "kind": "preference",
            "statement": "Prefers concise answers that show the code first.",
            "entities": [],
            "confidence": 0.88,
            "evidence_quote": "Keep answers concise; show the code first.",
        },
    ),
    (
        re.compile(r"\bBritish English\b", re.IGNORECASE),
        {
            "subject": "Profile",
            "subject_kind": "profile",
            "kind": "profile",
            "statement": "Writes in British English (e.g. 'organise', 'colour').",
            "entities": ["British English"],
            "confidence": 0.86,
            "evidence_quote": "I write in British English.",
        },
    ),
    (
        re.compile(
            r"\bProject Atlas\b.*\bFastAPI\b|\bFastAPI\b.*\bProject Atlas\b",
            re.IGNORECASE | re.DOTALL,
        ),
        {
            "subject": "Project Atlas",
            "subject_kind": "project",
            "kind": "project_fact",
            "statement": "Project Atlas is an internal inventory API built with FastAPI.",
            "entities": ["Project Atlas", "FastAPI"],
            "confidence": 0.9,
            "evidence_quote": "Project Atlas, an internal inventory API. I want FastAPI.",
        },
    ),
    (
        re.compile(r"\bPostgreSQL\b", re.IGNORECASE),
        {
            "subject": "Project Atlas",
            "subject_kind": "project",
            "kind": "project_fact",
            "statement": "Project Atlas stores its data in PostgreSQL.",
            "entities": ["Project Atlas", "PostgreSQL"],
            "confidence": 0.85,
            "evidence_quote": "FastAPI with PostgreSQL.",
        },
    ),
    (
        re.compile(r"\bAlembic\b", re.IGNORECASE),
        {
            "subject": "Project Atlas",
            "subject_kind": "project",
            "kind": "decision",
            "statement": "Project Atlas manages schema migrations with Alembic.",
            "entities": ["Project Atlas", "Alembic"],
            "confidence": 0.84,
            "evidence_quote": "Keep the schema migrations in Alembic.",
        },
    ),
    (
        re.compile(r"\bFly\.io\b", re.IGNORECASE),
        {
            "subject": "Project Atlas",
            "subject_kind": "project",
            "kind": "decision",
            "statement": "Project Atlas deploys as a single container on Fly.io.",
            "entities": ["Project Atlas", "Fly.io"],
            "confidence": 0.82,
            "evidence_quote": "Project Atlas will deploy as a single container on Fly.io.",
        },
    ),
)


def _synthetic_claims_for(prompt_text: str) -> list[dict[str, Any]]:
    content = prompt_text.split("--- CONTENT ---", 1)[-1]
    return [dict(claim) for pattern, claim in _CLAIM_RULES if pattern.search(content)]


class _DemoLlmHandler(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible handler serving `/v1/models` and `/v1/chat/completions`."""

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/v1/models":
            self._send_json(200, {"object": "list", "data": [{"id": DEMO_MODEL_ID}]})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        if self.path.rstrip("/") != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "not found"}})
            return

        user_text = ""
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
        messages = parsed.get("messages") if isinstance(parsed, dict) else None
        if isinstance(messages, list):
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    content = msg.get("content")
                    if isinstance(content, str):
                        user_text = content
                        break

        content_json = json.dumps({"claims": _synthetic_claims_for(user_text)})
        self._send_json(
            200,
            {
                "id": "chatcmpl-demo",
                "object": "chat.completion",
                "model": DEMO_MODEL_ID,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content_json},
                    }
                ],
                "usage": {"completion_tokens": max(1, len(content_json) // 4)},
            },
        )

    def log_message(self, format: str, *args: Any) -> None:
        return


# ---------------------------------------------------------------------------
# Demo orchestration
# ---------------------------------------------------------------------------


def run_demo(demo_dir: Path, *, on_stage: StageCallback | None = None) -> DemoSummary:
    """Run the complete Stage 0-4 pipeline offline on synthetic inputs inside *demo_dir*."""

    def _stage(message: str) -> None:
        if on_stage is not None:
            on_stage(message)

    demo_root = demo_dir.resolve()
    inputs_dir = demo_root / "sample_inputs"
    vault_dir = demo_root / "vault"

    # Never scribble over an unrelated directory: only empty dirs or prior demo runs are reused
    if demo_root.exists():
        if not demo_root.is_dir():
            raise FileExistsError(f"Demo target exists and is not a directory: {demo_root}")
        unexpected = sorted(
            child.name
            for child in demo_root.iterdir()
            if child.name not in {inputs_dir.name, vault_dir.name}
        )
        if unexpected:
            raise FileExistsError(
                f"Demo target {demo_root} is not empty (found: {', '.join(unexpected[:5])}). "
                "Choose a new or empty directory."
            )

    _stage("Writing synthetic sample inputs")
    _write_sample_inputs(inputs_dir)

    _stage("Initializing vault")
    paths = init_vault(vault_dir, use_git=False, raw_mode="copy")

    _stage("Stage 0: triage")
    triage_summary = run_triage([inputs_dir], vault_dir)
    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        write_triage_reports(manifest_db, vault_dir, triage_summary)
    finally:
        manifest_db.close()

    _stage("Stage 1: ingest")
    run_ingest(vault_dir)

    _stage("Stage 2: tier")
    tier_summary = run_tier(vault_dir, near_dedupe=True)

    _stage("Stage 3a: extract (offline loopback stub LLM)")
    server = HTTPServer(("127.0.0.1", 0), _DemoLlmHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, name="yourcontext-demo-llm", daemon=True)
    thread.start()
    try:
        run_extract(
            vault_dir,
            tiers=("A", "B"),
            base_url=f"http://127.0.0.1:{port}/v1",
            model="auto",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    _stage("Stage 3b: synthesize")
    synth_summary = run_synthesize(vault_dir, use_llm=False, allow_dirty=True)

    _stage("Stage 4: export")
    export_results = run_export(vault_dir, fmt="all")

    _stage("Stage 5: SQLite FTS5 & SafePull atom index")
    with SearchIndex(vault_dir) as idx:
        sync_stats = idx.sync()
        indexed_atoms = sum(idx.get_compartment_counts().values())

    with SafePullEngine(vault_dir, read_only_audit=True) as engine:
        pull_preview = engine.search_work("FastAPI PostgreSQL")

    context_files = sum(1 for _ in paths.context_dir.rglob("*.md"))

    return DemoSummary(
        vault_dir=paths.root,
        sample_inputs_dir=inputs_dir,
        archive_docs=tier_summary.total_docs,
        tier_counts=dict(tier_summary.tier_counts),
        claims_count=synth_summary.claims_total,
        context_files=context_files,
        unresolved_conflicts=synth_summary.unresolved_conflicts,
        exports_written=[res.output_path for res in export_results],
        indexed_units=sync_stats.units_indexed,
        indexed_atoms=indexed_atoms,
        safe_pull_work_hits=len(pull_preview.handles),
        safe_pull_withheld=dict(pull_preview.withheld),
    )
