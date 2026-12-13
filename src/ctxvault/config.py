"""Vault configuration schema and TOML persistence."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field, field_validator

from ctxvault.security import validate_loopback_url

RawMode = Literal["hardlink", "copy", "reference"]

DEFAULT_NOISE_DIRS: tuple[str, ...] = (
    "node_modules",
    ".git",
    "debug",
    "file-history",
    "shell-snapshots",
    "__pycache__",
    ".venv",
    "venv",
)


class LlmConfig(BaseModel):
    """Local OpenAI-compatible LLM server configuration."""

    base_url: str = "http://127.0.0.1:1234/v1"
    model: str = "auto"
    max_context_tokens: int = Field(default=16384, ge=1024)
    output_reserve_tokens: int = Field(default=2048, ge=128)
    timeout_seconds: float = Field(default=120.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def _check_loopback(cls, value: str) -> str:
        return validate_loopback_url(value)


class TriageConfig(BaseModel):
    """Deterministic Stage 0 triage guardrails and noise filters."""

    max_zip_members: int = Field(default=50_000, ge=1)
    max_zip_uncompressed_bytes: int = Field(default=20 * 1024**3, ge=1)
    max_zip_ratio: float = Field(default=100.0, gt=0)
    noise_dirs: list[str] = Field(default_factory=lambda: list(DEFAULT_NOISE_DIRS))


class VaultConfig(BaseModel):
    """Top-level configuration stored in `.ctxvault/config.toml`."""

    raw_mode: RawMode = "hardlink"
    llm: LlmConfig = Field(default_factory=LlmConfig)
    triage: TriageConfig = Field(default_factory=TriageConfig)


def load_config(path: Path) -> VaultConfig:
    """Load and validate a TOML vault configuration file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    llm_section = data.get("llm")
    if isinstance(llm_section, dict) and isinstance(llm_section.get("base_url"), str):
        validate_loopback_url(llm_section["base_url"])
    return VaultConfig.model_validate(data)


def save_config(config: VaultConfig, path: Path) -> None:
    """Persist a VaultConfig as TOML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = tomli_w.dumps(config.model_dump(mode="python"))
    path.write_text(serialized, encoding="utf-8")
