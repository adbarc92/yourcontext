"""TTY-aware live progress reporting for long-running pipeline stages."""

from __future__ import annotations

import sys
from collections.abc import Callable
from types import TracebackType

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)

ProgressCallback = Callable[[int, int, str], None]
"""Signature: `(completed, total, label) -> None`."""

_MAX_LABEL_CHARS = 48


def _stderr_is_tty() -> bool:
    # `sys.stderr` can be None (pythonw) or a replaced stream (CliRunner, pytest capture)
    isatty: object = getattr(sys.stderr, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (ValueError, OSError):
        return False


def _shorten_label(label: str) -> str:
    flat = " ".join(label.split())
    if len(flat) <= _MAX_LABEL_CHARS:
        return flat
    return "..." + flat[-(_MAX_LABEL_CHARS - 3) :]


class ProgressReporter:
    """Context manager wrapping a Rich progress bar; a silent no-op when disabled."""

    def __init__(self, description: str, *, enabled: bool) -> None:
        self.description = description
        self.enabled = enabled
        self._progress: Progress | None = None
        self._task_id: TaskID | None = None

    def __enter__(self) -> ProgressReporter:
        if self.enabled:
            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("[bold blue]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                TextColumn("{task.fields[label]}", markup=False, style="dim"),
                console=Console(stderr=True),
            )
            self._progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._progress is not None:
            self._progress.stop()
        self._progress = None
        self._task_id = None

    def update(self, completed: int, total: int, label: str = "") -> None:
        """Advance the bar to *completed* of *total*, showing an optional item *label*."""
        progress = self._progress
        if progress is None:
            return
        safe_total = max(0, total)
        safe_completed = max(0, min(completed, safe_total)) if safe_total else max(0, completed)
        short = _shorten_label(label)
        if self._task_id is None:
            self._task_id = progress.add_task(
                self.description,
                total=safe_total or None,
                completed=safe_completed,
                label=short,
            )
            return
        progress.update(
            self._task_id,
            total=safe_total or None,
            completed=safe_completed,
            label=short,
        )

    @property
    def callback(self) -> ProgressCallback:
        """Return a `ProgressCallback` suitable for `run_triage` / `run_extract`."""
        return self.update


def create_progress_reporter(
    description: str,
    *,
    enabled: bool | None = None,
) -> ProgressReporter:
    """Create a progress reporter; auto-enables only when stderr is an interactive TTY."""
    effective = _stderr_is_tty() if enabled is None else enabled
    return ProgressReporter(description, enabled=effective)
