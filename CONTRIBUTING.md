# Contributing to yourcontext

Thanks for helping! yourcontext handles extremely private data, so contributions are held to
two non-negotiable rules:

1. **Never weaken the privacy guarantees** in [`SECURITY.md`](SECURITY.md) (loopback-only
   HTTP, `trust_env=False`, read-only source inputs, archive guards, redacted reports).
2. **Synthetic fixtures only.** Never commit, paste, or attach real exports, transcripts,
   memories, file paths, or `triage-report.md` content. This applies to tests, issues, PRs,
   and screenshots.

## Development setup

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), and Git.

**macOS / Linux (`bash` / `zsh`):**

```bash
git clone https://github.com/adbarc92/yourcontext.git
cd yourcontext
uv sync
```

**Windows (`pwsh`):**

```powershell
git clone https://github.com/adbarc92/yourcontext.git
Set-Location yourcontext
uv sync
```

`uv sync` creates `.venv/` with the runtime dependencies plus the `dev` group (pytest,
ruff, mypy).

## Running the checks

All three must pass with zero errors before a PR is merged:

```bash
uv run python -m pytest -v
uv run python -m ruff check .
uv run python -m mypy src tests
```

- **pytest:** the whole suite runs offline. LLM calls are exercised against an in-process
  loopback mock OpenAI-compatible server (`mock_openai_server` in `tests/conftest.py`),
  never a real model.
- **ruff:** line length 100, rules `E, F, I, UP, B, SIM`. `uv run python -m ruff check . --fix`
  will fix import order and most style issues.
- **mypy:** `strict = true`. New code needs full type annotations.

Run `uv run python scripts/check_public_snapshot.py` from the repository root to check
the working copies of all tracked files, including tests. The readiness suite runs
the same check. For local checks, set `YOURCONTEXT_PRIVATE_PATTERNS` to one
case-insensitive regular expression per line. Keep those patterns out of Git.
Use generic paths like `/home/demo-user` in examples.

## Project layout

```text
src/yourcontext/
├── cli.py            # Typer CLI (init, triage, doctor, ingest, tier, extract, synthesize, export, ...)
├── security.py       # Loopback-only URL validation + httpx client factory
├── config.py         # .yourcontext/config.toml schema (pydantic)
├── triage.py         # Stage 0: hashing, bucketing, zip guards
├── reports.py        # Full + redacted triage reports
├── ingest.py         # Stage 1: adapter dispatch, logical-ID dedupe, raw assets
├── adapters/         # Pluggable SourceAdapters
│   ├── __init__.py   # SourceAdapter protocol, NormalizedDoc, helpers
│   ├── anthropic.py
│   ├── claude_code.py
│   └── documents.py
├── tier.py           # Stage 2: A/B/C tiers + MinHash near-dupes
├── llm.py            # Loopback OpenAI-compatible client, JSON repair, chunker
├── extract.py        # Stage 3a: checkpointed claim extraction
├── synthesize.py     # Stage 3b: split-ownership synthesis
└── export.py         # Stage 4: budgeted CLAUDE.md / AGENTS.md / context-bundle.md
```

See [`docs/architecture.md`](docs/architecture.md) for how the stages fit together.

## Adding a new `SourceAdapter`

Adapters turn one manifest entry (a file on disk or a zip member) into zero or more
normalized Markdown documents for `10_archive/`. The protocol is defined in
[`src/yourcontext/adapters/__init__.py`](src/yourcontext/adapters/__init__.py):

```python
class SourceAdapter(Protocol):
    name: str

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool: ...

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]: ...
```

### Step 1: Create the adapter module

Create `src/yourcontext/adapters/<your_source>.py`. A minimal example for a hypothetical
`notes-export.json` format:

```python
"""Adapter for a hypothetical notes app JSON export."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import BinaryIO

import ijson

from yourcontext.adapters import (
    NormalizedDoc,
    entry_display_relpath,
    entry_source_hash,
    make_doc_id,
    normalize_timestamp,
)
from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry


class NotesExportAdapter:
    name = "notes_export"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        # Cheap checks first: filename / extension / triage bucket.
        # If you must sniff content, read a small prefix only. The caller rewinds the stream.
        return PurePosixPath(entry.relpath).name.lower() == "notes-export.json"

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        # Stream, never json.load() a whole multi-GB file.
        for note in ijson.items(stream, "item"):
            note_id = str(note.get("id", ""))
            body = str(note.get("body", ""))[: config.max_inline_text_bytes]
            created = normalize_timestamp(note.get("created"))
            yield NormalizedDoc(
                doc_id=make_doc_id("notes", note_id or body[:64]),
                logical_id=f"notes:{note_id}" if note_id else None,  # enables snapshot dedupe
                source_type="document",          # see Step 3 for tiering
                archive_subdir="documents",
                title=str(note.get("title") or "Untitled note"),
                created_at=created,
                updated_at=normalize_timestamp(note.get("updated"), fallback=created),
                body_markdown=body,
                source_hash=entry_source_hash(entry),
                source_relpath=entry_display_relpath(entry),
                asset_ref=asset_ref,
                message_count=1,
                size_bytes=len(body.encode("utf-8")),
            )
```

Guidelines:

- **Read-only.** Only read from `stream`. Never open, write, move, or delete the source path.
- **Stream large inputs** (`ijson`, line-by-line JSONL, bounded `read()`s). Respect
  `config.max_inline_text_bytes` and use `truncate_blob()` for tool output or code blobs.
- **No network, ever.** Adapters must not import `httpx`/`requests` or call out anywhere.
- **Deterministic IDs.** Build `doc_id` with `make_doc_id()` from stable keys, so
  re-ingesting produces identical filenames.
- **Set `logical_id`** whenever the source has a stable identity across repeated exports
  (conversation UUID, note ID, session ID). Ingest uses it to keep only the most complete
  snapshot.
- **Normalize timestamps** with `normalize_timestamp()` (whole-second UTC `...Z`).

### Step 2: Register it for Stage 1

Add an instance to `DEFAULT_ADAPTERS` in `src/yourcontext/ingest.py`. Order matters: the
**first** adapter whose `can_handle()` returns `True` wins, so place specific adapters
before the generic `DocumentArtifactAdapter`.

If your format can't be recognized by the existing Stage 0 buckets in
`src/yourcontext/triage.py` (`AdapterBucket` in `src/yourcontext/db.py`), add a bucket and a
classification rule there too, and update the redacted report allow-lists in
`reports.py` if needed.

### Step 3: Pick a `source_type` and tier

Stage 2 assigns signal tiers from `source_type` (`src/yourcontext/tier.py`):

- Tier A types: curated memories / rules (e.g. `anthropic_memory`, `claude_code_rules`).
- Tier B types: conversations and documents (e.g. `anthropic_chat`, `document`).
- Anything else defaults to Tier C (archive-only, not mined by `extract`).

Reuse an existing type if it fits. If you introduce a new one, add it to the right set in
`tier.py` and add a test for its tier.

### Step 4: Write synthetic tests

Add `tests/test_adapter_<your_source>.py`:

- Build inputs **in code** inside `tmp_path` (see `tests/conftest.py` for examples that
  generate synthetic Anthropic exports, `.claude/` trees, zips, and documents).
- Use obviously fake content ("Synthetic note", `proj-1`, `user@example.com`).
- Cover at minimum: `can_handle` positive/negative cases, a normal extract, a malformed
  or truncated input, a zip-member input, and logical-ID dedupe across two snapshots.
- Run an end-to-end `init → triage → ingest → tier` on your fixture and assert on the
  resulting `10_archive/` frontmatter.

**Never** add real export files, even "anonymized" ones, to the repository.

### Step 5: Document it

Add a row to the *Supported sources* table in `README.md`, and mention any new bucket
or source type in `docs/architecture.md`.

## Pull request checklist

- [ ] `pytest`, `ruff check .`, and `mypy src tests` all pass locally
- [ ] New behaviour has synthetic-only tests
- [ ] No new network calls outside `yourcontext.security.create_local_http_client`
- [ ] No writes outside the vault directory; source inputs stay read-only
- [ ] Docs updated (`README.md`, `docs/architecture.md`, `SECURITY.md` if the threat model changed)
- [ ] No personal paths, usernames, machine details, or real data anywhere in the diff

## Reporting bugs

Open an issue with your OS, Python version, yourcontext version, the command you ran, and,
if relevant, the **redacted** `90_review/triage-stats-safe.md`. Please do not attach
`triage-report.md` or any vault content. Security issues: see [`SECURITY.md`](SECURITY.md).
