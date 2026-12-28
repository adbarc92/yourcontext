"""Zero-dependency live filesystem watcher for incremental vault intake and FTS5 sync."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from yourcontext.adapters import SourceAdapter, get_default_adapters
from yourcontext.config import DEFAULT_NOISE_DIRS, LiveSourceConfig, RawMode
from yourcontext.export import run_export
from yourcontext.index import SearchIndex
from yourcontext.ingest import run_ingest
from yourcontext.live_sources import collect_live_files, live_source_root
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage

_WATCH_EXTRA_NOISE_DIRS: frozenset[str] = frozenset(
    {".obsidian", ".yourcontext", ".ctxvault", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
)

_LIVE_SOURCE_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("claude_code", ".claude/projects"),
    ("codex", ".codex/sessions"),
    ("obsidian", "Documents/Obsidian"),
    ("obsidian", "Obsidian"),
    ("cursor", ".cursor/chats"),
    ("windsurf", ".windsurf/chats"),
)


class LiveSourceSpec(BaseModel):
    """Describes a candidate local AI transcript or note directory for live watching."""

    name: str
    path: Path
    kind: str
    exists: bool = False


class WatchCycleStats(BaseModel):
    """Telemetry returned by a single `VaultWatcher.run_once()` poll cycle."""

    cycle: int = Field(ge=1)
    changed_files: int = Field(ge=0)
    docs_ingested: int = Field(ge=0)
    index_units: int = Field(ge=0)
    elapsed_ms: float = Field(ge=0.0)


def detect_live_sources(*, home_dir: Path | None = None) -> list[Path]:
    """Read-only discovery of existing local AI transcript and note directories."""
    base = (home_dir if home_dir is not None else Path.home()).expanduser()
    found: list[Path] = []
    seen: set[Path] = set()
    for _, rel in _LIVE_SOURCE_CANDIDATES:
        candidate = base / Path(rel)
        try:
            if candidate.is_dir():
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
        except OSError:
            continue
    return found


def _is_same_or_under(path: Path, ancestor: Path) -> bool:
    return path == ancestor or path.is_relative_to(ancestor)


class VaultWatcher:
    """Lightweight polling watcher that incrementally ingests, tiers, and indexes changes."""

    def __init__(
        self,
        vault_dir: Path,
        watch_paths: Sequence[Path],
        raw_mode: RawMode = "reference",
        *,
        adapters: Sequence[SourceAdapter] | None = None,
        noise_dirs: Sequence[str] | None = None,
        live_sources: Sequence[LiveSourceConfig] | None = None,
        refresh_exports: bool = False,
    ) -> None:
        """Watch `watch_paths` for ingestion and `live_sources` for in-place reindexing.

        `live_sources` only selects what triggers a sync; `SearchIndex.sync()` itself indexes
        the live sources declared in the vault's `config.toml`.
        """
        self.vault_dir = vault_dir.resolve()
        self._live_sources: tuple[LiveSourceConfig, ...] = tuple(live_sources or ())
        self._refresh_exports = refresh_exports
        # Never ingest from a read-only live source, even if a watch path overlaps it.
        self._read_only_roots: tuple[Path, ...] = tuple(
            live_source_root(source) for source in self._live_sources if source.read_only
        )
        self.raw_mode: RawMode = raw_mode
        self._adapters: tuple[SourceAdapter, ...] = (
            tuple(adapters) if adapters is not None else get_default_adapters()
        )
        base_noise = set(DEFAULT_NOISE_DIRS) if noise_dirs is None else set(noise_dirs)
        self._noise_dirs_lower: frozenset[str] = frozenset(
            d.lower() for d in (base_noise | _WATCH_EXTRA_NOISE_DIRS)
        )

        safe_paths: list[Path] = []
        seen_paths: set[Path] = set()
        for raw_path in watch_paths:
            try:
                resolved = raw_path.resolve()
            except (OSError, RuntimeError):
                resolved = raw_path.absolute()
            # Never watch the vault directory (or anything inside it) to avoid feedback loops.
            if _is_same_or_under(resolved, self.vault_dir):
                continue
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                safe_paths.append(resolved)
        self.watch_paths: tuple[Path, ...] = tuple(safe_paths)

        self._snapshot: dict[str, tuple[int, int]] = {}
        self._live_snapshot: dict[str, tuple[int, int]] = {}
        self._live_reconciled: bool = False
        self._cycle: int = 0
        self._last_index_units: int = 0

    def _is_ingest_blocked(self, path: Path) -> bool:
        return any(
            _is_same_or_under(path, root) for root in (self.vault_dir, *self._read_only_roots)
        )

    def _scan_live_snapshot(self) -> dict[str, tuple[int, int]]:
        live_files = collect_live_files(self._live_sources, self.vault_dir)
        return {key: (mtime_ns, size) for key, (_, mtime_ns, size) in live_files.items()}

    def _scan_snapshot(self) -> dict[str, tuple[int, int]]:
        """Build a lightweight `{path_str: (mtime_ns, size_bytes)}` snapshot."""
        snapshot: dict[str, tuple[int, int]] = {}
        for root in self.watch_paths:
            try:
                if not root.exists():
                    continue
                if root.is_symlink() or root.is_junction() or self._is_ingest_blocked(root):
                    continue
                if root.is_file():
                    st = root.stat()
                    snapshot[str(root)] = (st.st_mtime_ns, st.st_size)
                    continue
            except OSError:
                continue

            for dirpath, dirnames, filenames in root.walk(follow_symlinks=False):
                kept_dirs: list[str] = []
                for dname in dirnames:
                    if dname.lower() in self._noise_dirs_lower:
                        continue
                    dpath = dirpath / dname
                    try:
                        if dpath.is_symlink() or dpath.is_junction():
                            continue
                        if self._is_ingest_blocked(dpath.resolve()):
                            continue
                    except OSError:
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in filenames:
                    fpath = dirpath / fname
                    try:
                        if fpath.is_symlink() or fpath.is_junction():
                            continue
                        st = fpath.stat()
                    except OSError:
                        continue
                    snapshot[str(fpath)] = (st.st_mtime_ns, st.st_size)
        return snapshot

    def run_once(self) -> WatchCycleStats:
        """Scan watched paths once; run incremental triage->ingest->tier->sync if changed."""
        t0 = time.perf_counter()
        self._cycle += 1

        current = self._scan_snapshot()
        added_or_modified = [
            path_str for path_str, sig in current.items() if self._snapshot.get(path_str) != sig
        ]
        removed = [path_str for path_str in self._snapshot if path_str not in current]
        live_current = self._scan_live_snapshot()
        # Symmetric difference of (path, signature) pairs covers adds, edits, and deletions.
        live_changed = {key for key, _ in live_current.items() ^ self._live_snapshot.items()}
        changed_files = len(added_or_modified) + len(removed) + len(live_changed)
        needs_initial_live_reconcile = bool(self._live_sources) and not self._live_reconciled

        if changed_files == 0 and not needs_initial_live_reconcile:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return WatchCycleStats(
                cycle=self._cycle,
                changed_files=0,
                docs_ingested=0,
                index_units=self._last_index_units,
                elapsed_ms=elapsed_ms,
            )

        docs_ingested = 0
        if added_or_modified:
            changed_paths = [Path(p) for p in sorted(added_or_modified)]
            triage_summary = run_triage(changed_paths, self.vault_dir)
            ingest_summary = run_ingest(
                self.vault_dir,
                raw_mode=self.raw_mode,
                run_id=triage_summary.run_id,
                adapters=self._adapters,
            )
            docs_ingested = ingest_summary.docs_written
            run_tier(self.vault_dir)

        with SearchIndex(self.vault_dir) as idx:
            sync_stats = idx.sync()
        if (live_changed or sync_stats.files_removed > 0) and self._refresh_exports:
            run_export(self.vault_dir, fmt="capsule")

        self._snapshot = current
        self._live_snapshot = live_current
        self._live_reconciled = True
        self._last_index_units = sync_stats.units_indexed
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return WatchCycleStats(
            cycle=self._cycle,
            changed_files=changed_files,
            docs_ingested=docs_ingested,
            index_units=sync_stats.units_indexed,
            elapsed_ms=elapsed_ms,
        )

    def watch_loop(
        self,
        *,
        interval_sec: float = 5.0,
        max_cycles: int | None = None,
        on_cycle: Callable[[WatchCycleStats], None] | None = None,
    ) -> list[WatchCycleStats]:
        """Poll continuously until `max_cycles` is reached or `KeyboardInterrupt` is raised."""
        history: list[WatchCycleStats] = []
        try:
            while max_cycles is None or len(history) < max_cycles:
                stats = self.run_once()
                history.append(stats)
                if on_cycle is not None:
                    on_cycle(stats)
                if max_cycles is not None and len(history) >= max_cycles:
                    break
                if interval_sec > 0:
                    time.sleep(interval_sec)
        except KeyboardInterrupt:
            pass
        return history
