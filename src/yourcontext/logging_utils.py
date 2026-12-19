"""Leak-safe `--log-only` console routing for private local CLI runs.

When `--log-only` is active:
- Detailed Rich console output, warnings, paths, and error tracebacks are written ONLY to
  `<vault>/.yourcontext/logs/<command>-<UTC>.log`.
- Stdout receives ONLY a compact allowlisted JSON line with numeric aggregate counts and
  boolean status — zero file paths, zero filenames, zero chat snippets, and zero raw error text.
- Stderr receives nothing.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from rich.console import Console

from yourcontext.config import RawMode
from yourcontext.vault import resolve_existing_vault_paths, resolve_vault_paths

_ERROR_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

# String metrics are emitted only for these keys, and only when the value passes its validator.
_STRING_METRIC_ALLOWLIST: dict[str, Callable[[str], bool]] = {
    "raw_mode": lambda value: value in get_args(RawMode),
    "error_type": lambda value: _ERROR_TYPE_RE.fullmatch(value) is not None,
}


def _log_path_for(
    vault_dir: Path | None,
    command: str,
    *,
    create_missing_vault: bool = False,
) -> Path:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    if vault_dir is not None and vault_dir.is_dir():
        logs_dir = resolve_existing_vault_paths(vault_dir).logs_dir
    elif vault_dir is not None and create_missing_vault:
        logs_dir = resolve_vault_paths(vault_dir).logs_dir
    else:
        logs_dir = Path.cwd() / ".yourcontext_logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir / f"{command}-{ts}.log"


def emit_safe_metrics(
    command: str,
    *,
    ok: bool,
    metrics: dict[str, int | float | bool | str | None],
) -> None:
    """Emit strictly allowlisted scalar metrics to stdout (zero paths or private text)."""
    payload: dict[str, Any] = {"command": command, "ok": ok}
    for key, val in metrics.items():
        if isinstance(val, (int, float, bool)) or val is None:
            payload[key] = val
        elif isinstance(val, str):
            # Only explicitly allowlisted enum/identifier keys; any other string key is dropped.
            is_allowed = _STRING_METRIC_ALLOWLIST.get(key)
            if is_allowed is not None and is_allowed(val):
                payload[key] = val
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


class LogOnlySession:
    """Context capturing all Rich output and tracebacks into a private vault log file."""

    def __init__(
        self,
        vault_dir: Path | None,
        command: str,
        *,
        create_missing_vault: bool = False,
    ) -> None:
        self.command = command
        self.log_path = _log_path_for(
            vault_dir, command, create_missing_vault=create_missing_vault
        )
        self._fh = self.log_path.open("a", encoding="utf-8")
        self.file_console = Console(file=self._fh, no_color=True, width=120)

    def write_line(self, text: str) -> None:
        self._fh.write(text.rstrip("\n") + "\n")
        self._fh.flush()

    def write_exception(self, exc: BaseException) -> None:
        self._fh.write(f"\n[ERROR] {type(exc).__name__}: {exc}\n")
        self._fh.write(traceback.format_exc())
        self._fh.flush()

    def close(self) -> None:
        self._fh.flush()
        self._fh.close()


@contextmanager
def open_log_only_session(
    vault_dir: Path | None,
    command: str,
    *,
    create_missing_vault: bool = False,
) -> Iterator[LogOnlySession]:
    """Open a `LogOnlySession` and guarantee its file handle is flushed and closed."""
    session = LogOnlySession(vault_dir, command, create_missing_vault=create_missing_vault)
    try:
        yield session
    finally:
        session.close()
