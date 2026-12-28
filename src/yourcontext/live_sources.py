"""Read-only discovery, health checks, and rendering for in-place live sources."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from yourcontext.config import LiveSourceConfig, load_config

LIVE_PREFIX = "live:"
_GIT_TIMEOUT_SECONDS = 3.0
_MAX_NOTES_CHARS = 160

# Vault-managed directories are already indexed (or private) and must never be re-indexed as live.
_VAULT_MANAGED_DIRS: frozenset[str] = frozenset(
    {
        "00_raw",
        "10_archive",
        "20_context",
        "30_exports",
        "90_review",
        ".yourcontext",
        ".ctxvault",
    }
)


class LiveSourceHealth(BaseModel):
    """Read-only health snapshot of one configured live source."""

    name: str
    namespace: str
    path: str
    exists: bool
    file_count: int = 0
    stale_file_count: int = 0
    git_branch: str | None = None
    git_behind_count: int | None = None
    warnings: list[str] = Field(default_factory=list)


def load_live_sources(config_path: Path) -> list[LiveSourceConfig]:
    """Load configured live sources, skipping config validation when none are declared."""
    if not config_path.is_file():
        return []
    if "live_sources" not in config_path.read_text(encoding="utf-8", errors="replace"):
        return []
    return load_config(config_path).live_sources


def live_source_root(source: LiveSourceConfig) -> Path:
    """Return the resolved root directory of a live source."""
    return Path(source.path).expanduser().resolve()


def _fold(value: str) -> str:
    return value.lower() if os.name == "nt" else value


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def iter_live_source_files(source: LiveSourceConfig) -> list[tuple[str, Path]]:
    """Return sorted `(posix_relpath, absolute_path)` pairs without following any links."""
    root = live_source_root(source)
    excludes = {
        cleaned
        for raw in source.exclude
        if (cleaned := _fold(raw.strip().replace("\\", "/").removeprefix("./").strip("/")))
    }
    extensions = tuple(
        "." + cleaned
        for raw in source.include_extensions
        if (cleaned := raw.strip().lower().lstrip("."))
    )

    def excluded(name: str, rel: str) -> bool:
        # The walk is top-down, so matching a directory's exact relpath prunes its whole prefix.
        return _fold(name) in excludes or _fold(rel) in excludes

    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"

        kept: list[str] = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if excluded(name, prefix + name) or _is_link(full):
                continue
            # Catches escapes through reparse points that are neither symlinks nor junctions.
            if Path(os.path.realpath(full)).is_relative_to(root):
                kept.append(name)
        dirnames[:] = kept

        for name in filenames:
            rel = prefix + name
            if not name.lower().endswith(extensions) or excluded(name, rel):
                continue
            full = os.path.join(dirpath, name)
            if not _is_link(full) and os.path.isfile(full):
                found.append((rel, Path(full)))
    found.sort(key=lambda item: item[0])
    return found


def collect_live_files(
    sources: Sequence[LiveSourceConfig], vault_root: Path
) -> dict[str, tuple[Path, int, int]]:
    """Map `live:<ns>:<relpath>` to `(path, mtime_ns, size)`, skipping vault-managed files."""
    collected: dict[str, tuple[Path, int, int]] = {}
    for source in sources:
        root = live_source_root(source)
        overlaps = root.is_relative_to(vault_root) or vault_root.is_relative_to(root)
        for rel, path in iter_live_source_files(source):
            if (
                overlaps
                and path.is_relative_to(vault_root)
                and path.relative_to(vault_root).parts[0] in _VAULT_MANAGED_DIRS
            ):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            key = f"{LIVE_PREFIX}{source.effective_namespace}:{rel}"
            collected[key] = (path, st.st_mtime_ns, st.st_size)
    return collected


def _run_git(root: Path, *args: str) -> str | None:
    env = {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE"}}
    env["LC_ALL"] = "C"
    # --no-optional-locks stops `status` rewriting .git/index; fsmonitor could run a repo's hook.
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            check=False,
            encoding="utf-8",
            env=env,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_state(root: Path) -> tuple[str | None, int | None]:
    status = _run_git(root, "status", "-sb", "--untracked-files=no", "--ignore-submodules=all")
    if not status or not status.startswith("## "):
        return None, None
    head = status.splitlines()[0].removeprefix("## ")
    if head.startswith("HEAD (no branch)"):
        return "(detached)", None
    head = head.removeprefix("No commits yet on ").removeprefix("Initial commit on ")
    branch = head.split("...", 1)[0].strip() or None
    behind = _run_git(root, "rev-list", "--count", "HEAD..@{u}")
    return branch, int(behind) if behind is not None and behind.isdigit() else None


def inspect_live_source_health(source: LiveSourceConfig) -> LiveSourceHealth:
    """Compute file, staleness, and local Git health without modifying the source."""
    root = live_source_root(source)
    health = LiveSourceHealth(
        name=source.name,
        namespace=source.effective_namespace,
        path=str(root),
        exists=root.is_dir(),
    )
    if not health.exists:
        health.warnings.append("path missing")
        return health

    cutoff = time.time() - source.staleness_days * 86_400
    for _, path in iter_live_source_files(source):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        health.file_count += 1
        if mtime < cutoff:
            health.stale_file_count += 1
    health.git_branch, health.git_behind_count = _git_state(root)

    if health.file_count == 0:
        health.warnings.append("no matching files")
    if health.stale_file_count:
        health.warnings.append(f"{health.stale_file_count} stale (>{source.staleness_days}d)")
    if health.git_behind_count:
        health.warnings.append(f"behind upstream by {health.git_behind_count}")
    return health


def _cell(value: str) -> str:
    return " ".join(value.split()).replace("|", "\\|")


def render_live_sources_markdown(health_list: Sequence[LiveSourceHealth]) -> str:
    """Render a compact health table; absolute paths are omitted because capsules get shared."""
    if not health_list:
        return ""
    lines = [
        "## Live Sources",
        "",
        "| Source | Namespace | Files | Stale | Git | Notes |",
        "|---|---|---|---|---|---|",
    ]
    for health in health_list:
        git = health.git_branch or "-"
        if health.git_behind_count:
            git += f" (behind {health.git_behind_count})"
        notes = "; ".join(health.warnings)[:_MAX_NOTES_CHARS] or "ok"
        lines.append(
            f"| {_cell(health.name)} | `{LIVE_PREFIX}{_cell(health.namespace)}` "
            f"| {health.file_count} | {health.stale_file_count} | {_cell(git)} | {_cell(notes)} |"
        )
    return "\n".join(lines)


def fit_live_sources_markdown(health_list: Sequence[LiveSourceHealth], max_bytes: int) -> str:
    """Render as many sources as fit in *max_bytes* of UTF-8, or `""` if none do."""
    total = len(health_list)
    for keep in range(total, 0, -1):
        text = render_live_sources_markdown(health_list[:keep])
        if keep < total:
            text += f"\n\n_+{total - keep} more live sources omitted._"
        if len(text.encode("utf-8")) <= max_bytes:
            return text
    return ""
