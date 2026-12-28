"""Local SafePull policy and default vault selection."""

import os
import tempfile
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from yourcontext.vault import resolve_existing_vault_paths

DomainProfile = Literal["general", "software", "medical", "legal", "research"]

DEFAULT_VAULT_POINTER_PATH = Path.home() / ".yourcontext" / "default-vault"
HARD_CEILINGS: dict[str, int] = {
    "max_search_bytes": 4096,
    "max_fetch_bytes": 8192,
    "max_sensitive_bytes": 4096,
    "max_handles_per_fetch": 5,
    "max_qid_points_per_session": 12,
}


class BudgetConfig(BaseModel, validate_assignment=True):
    max_search_bytes: int = 2500
    max_fetch_bytes: int = 5000
    max_sensitive_bytes: int = 3000
    max_handles_per_fetch: int = 3
    max_qid_points_per_session: int = 6
    strict_amount_redaction: bool = False

    @field_validator(
        "max_search_bytes",
        "max_fetch_bytes",
        "max_sensitive_bytes",
        "max_handles_per_fetch",
        "max_qid_points_per_session",
    )
    @classmethod
    def clamp_budget(cls, value: int, info: ValidationInfo) -> int:
        assert info.field_name is not None
        return max(1, min(value, HARD_CEILINGS[info.field_name]))


class ClassificationConfig(BaseModel):
    work_profile: DomainProfile = "general"
    work_terms: list[str] = Field(default_factory=list)
    work_globs: list[str] = Field(default_factory=list)
    allow_work_context_globs: list[str] = Field(default_factory=lambda: ["20_context/**"])
    hard_block_globs: list[str] = Field(default_factory=list)
    extra_psych_terms: list[str] = Field(default_factory=list)
    extra_deny_terms: list[str] = Field(default_factory=list)
    folder_overrides: dict[str, str] = Field(default_factory=dict)


class Layer2SubspaceConfig(BaseModel):
    enabled: bool = False
    psych_reject_threshold: float = 0.58
    bio_reject_threshold: float = 0.62


class Layer3DistillConfig(BaseModel):
    enabled: bool = False
    allow_scrubbed_fallback: bool = False
    max_distilled_bytes: int = 2000


class SafePullPolicy(BaseModel):
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    classification: ClassificationConfig = Field(default_factory=ClassificationConfig)
    layer2_subspace: Layer2SubspaceConfig = Field(default_factory=Layer2SubspaceConfig)
    layer3_distill: Layer3DistillConfig = Field(default_factory=Layer3DistillConfig)


def load_safe_pull_policy(vault_dir: Path) -> SafePullPolicy:
    path = resolve_existing_vault_paths(vault_dir).meta_dir / "safe-pull.toml"
    try:
        with path.open("rb") as stream:
            return SafePullPolicy.model_validate(tomllib.load(stream))
    except FileNotFoundError:
        return SafePullPolicy()


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False
    ) as stream:
        stream.write(content)
        stream.close()
        os.replace(stream.name, path)


def _vault_directory(path: Path) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=True)
        if resolved.is_dir():
            return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError("The configured vault directory is missing or inaccessible.")


def set_default_vault_pointer(vault_dir: Path, *, pointer_file: Path | None = None) -> Path:
    directory = _vault_directory(vault_dir)
    pointer = pointer_file or DEFAULT_VAULT_POINTER_PATH
    try:
        _write_atomic(pointer, f"{directory}\n")
    except OSError:
        raise ValueError("Cannot save the default vault pointer.") from None
    return pointer


def resolve_pull_vault(vault_arg: Path | None = None, *, pointer_file: Path | None = None) -> Path:
    if vault_arg is not None:
        return _vault_directory(vault_arg)
    configured = os.getenv("YOURCONTEXT_VAULT", "").strip()
    if not configured:
        pointer = pointer_file or DEFAULT_VAULT_POINTER_PATH
        try:
            configured = pointer.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            raise ValueError("Cannot read the default vault pointer.") from None
    if not configured:
        raise ValueError("No vault configured. Set --vault, YOURCONTEXT_VAULT or a default vault.")
    return _vault_directory(Path(configured))
