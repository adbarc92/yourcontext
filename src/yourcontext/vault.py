"""Vault directory layout initialization."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from yourcontext.config import RawMode, VaultConfig, save_config
from yourcontext.db import ManifestDB, StateDB

ARCHIVE_SUBDIRS: tuple[str, ...] = (
    "anthropic-chats",
    "anthropic-projects",
    "anthropic-memories",
    "chatgpt-chats",
    "gemini-chats",
    "claude-code",
    "documents",
    "artifacts",
)

CONTEXT_SUBDIRS: tuple[str, ...] = (
    "manual",
    "projects",
    "topics",
    "entities",
)

DEFAULT_GITIGNORE = """# yourcontext machine state and large binary assets
.yourcontext/
00_raw/assets/
"""

DEFAULT_ALIASES_YAML = """# Human-owned canonical entity names and aliases for [[WikiLinks]]
# Format:
# entities:
#   Canonical Name:
#     - alias one
#     - alias two
entities: {}
"""

DEFAULT_RESOLUTIONS_YAML = """# Human-owned conflict resolutions, rejected claims, and promotions.
# yourcontext reads this file during synthesis and NEVER overwrites it.
conflicts: {}
rejected_claims: []
promoted_claims: []
"""


@dataclass(frozen=True)
class VaultPaths:
    """Resolved paths inside a yourcontext directory."""

    root: Path
    meta_dir: Path
    config_path: Path
    manifest_db_path: Path
    state_db_path: Path
    claims_path: Path
    logs_dir: Path
    raw_assets_dir: Path
    archive_dir: Path
    context_dir: Path
    manual_context_dir: Path
    exports_dir: Path
    review_dir: Path
    aliases_path: Path
    resolutions_path: Path


def _build_vault_paths(root: Path, meta_dir: Path) -> VaultPaths:
    context_dir = root / "20_context"
    return VaultPaths(
        root=root,
        meta_dir=meta_dir,
        config_path=meta_dir / "config.toml",
        manifest_db_path=meta_dir / "manifest.sqlite",
        state_db_path=meta_dir / "state.sqlite",
        claims_path=meta_dir / "claims.jsonl",
        logs_dir=meta_dir / "logs",
        raw_assets_dir=root / "00_raw" / "assets",
        archive_dir=root / "10_archive",
        context_dir=context_dir,
        manual_context_dir=context_dir / "manual",
        exports_dir=root / "30_exports",
        review_dir=root / "90_review",
        aliases_path=context_dir / "aliases.yaml",
        resolutions_path=context_dir / "resolutions.yaml",
    )


def resolve_vault_paths(vault_dir: Path) -> VaultPaths:
    """Compute canonical paths for a vault directory."""
    root = vault_dir.resolve()
    return _build_vault_paths(root, root / ".yourcontext")


def resolve_existing_vault_paths(vault_dir: Path) -> VaultPaths:
    """Resolve paths for an existing vault without creating directories.

    Prefers `.yourcontext/`, falls back to legacy `.ctxvault/` if present, and
    otherwise defaults to `.yourcontext/`.
    """
    root = vault_dir.resolve()
    yourcontext_dir = root / ".yourcontext"
    ctxvault_dir = root / ".ctxvault"
    if yourcontext_dir.is_dir():
        meta_dir = yourcontext_dir
    elif ctxvault_dir.is_dir():
        meta_dir = ctxvault_dir
    else:
        meta_dir = yourcontext_dir
    return _build_vault_paths(root, meta_dir)


def init_vault(
    vault_dir: Path,
    *,
    use_git: bool = True,
    raw_mode: RawMode = "hardlink",
) -> VaultPaths:
    """Create the vault directory tree, starter configs, SQLite DBs, and optional Git repo.

    Safe to re-run on an existing vault: never overwrites human-edited config, aliases,
    resolutions, or .gitignore.
    """
    paths = resolve_vault_paths(vault_dir)

    for directory in (
        paths.root,
        paths.meta_dir,
        paths.logs_dir,
        paths.raw_assets_dir,
        paths.archive_dir,
        *(paths.archive_dir / sub for sub in ARCHIVE_SUBDIRS),
        paths.context_dir,
        *(paths.context_dir / sub for sub in CONTEXT_SUBDIRS),
        paths.exports_dir,
        paths.review_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    gitignore_path = paths.root / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text(DEFAULT_GITIGNORE, encoding="utf-8")

    if not paths.config_path.exists():
        save_config(VaultConfig(raw_mode=raw_mode), paths.config_path)

    if not paths.aliases_path.exists():
        paths.aliases_path.write_text(DEFAULT_ALIASES_YAML, encoding="utf-8")

    if not paths.resolutions_path.exists():
        paths.resolutions_path.write_text(DEFAULT_RESOLUTIONS_YAML, encoding="utf-8")

    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        manifest_db.init_schema()
    finally:
        manifest_db.close()

    state_db = StateDB(paths.state_db_path)
    try:
        state_db.init_schema()
    finally:
        state_db.close()

    if use_git and not (paths.root / ".git").exists():
        subprocess.run(
            ["git", "init"],
            cwd=paths.root,
            check=True,
            capture_output=True,
            text=True,
        )

    return paths
