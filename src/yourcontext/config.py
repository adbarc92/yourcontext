"""Vault configuration schema and TOML persistence."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field, field_validator, model_validator

from yourcontext.security import validate_loopback_url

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

DEFAULT_LIVE_SOURCE_EXCLUDES: tuple[str, ...] = (
    "cache",
    ".git",
    ".obsidian",
    ".trash",
    "approvals/_journal",
    "node_modules",
    "__pycache__",
    ".venv",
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

    @model_validator(mode="after")
    def _check_context_budget(self) -> LlmConfig:
        if self.output_reserve_tokens >= self.max_context_tokens - 512:
            raise ValueError(
                "output_reserve_tokens must leave at least 512 tokens inside max_context_tokens."
            )
        return self


class TriageConfig(BaseModel):
    """Deterministic Stage 0 triage guardrails and noise filters."""

    max_zip_members: int = Field(default=50_000, ge=1)
    max_zip_uncompressed_bytes: int = Field(default=20 * 1024**3, ge=1)
    max_zip_ratio: float = Field(default=100.0, gt=0)
    noise_dirs: list[str] = Field(default_factory=lambda: list(DEFAULT_NOISE_DIRS))


class PipelineConfig(BaseModel):
    """Stages 1-4 ingestion, tiering, extraction, synthesis, and export settings."""

    max_inline_text_bytes: int = Field(default=5 * 1024 * 1024, ge=4096)
    max_tool_result_chars: int = Field(default=1200, ge=100)
    max_tier_b_tokens: int = Field(default=250_000, ge=1000)
    min_confidence: float = Field(default=0.65, ge=0.0, le=1.0)
    min_claims_for_dedicated_file: int = Field(default=3, ge=1)
    export_claude_budget_bytes: int = Field(default=6 * 1024, ge=512)
    export_agents_budget_bytes: int = Field(default=6 * 1024, ge=512)
    export_bundle_budget_bytes: int = Field(default=24 * 1024, ge=512)
    export_capsule_budget_bytes: int = Field(default=12 * 1024, ge=512)
    near_dupe_threshold: float = Field(default=0.85, gt=0.0, le=1.0)


class LiveSourceConfig(BaseModel):
    """An external note directory indexed in place without copying it into the vault."""

    name: str
    path: str = Field(min_length=1)
    read_only: bool = True
    exclude: list[str] = Field(default_factory=lambda: list(DEFAULT_LIVE_SOURCE_EXCLUDES))
    include_extensions: list[str] = Field(default_factory=lambda: [".md"])
    namespace: str | None = None
    staleness_days: int = Field(default=14, ge=1)

    @property
    def effective_namespace(self) -> str:
        """Namespace used in `live:<namespace>:<relpath>` index keys (defaults to `name`)."""
        return (self.namespace or self.name).strip()

    @model_validator(mode="after")
    def _check_namespace(self) -> LiveSourceConfig:
        namespace = self.effective_namespace
        if not namespace or any(ch in namespace for ch in ":/\\\r\n"):
            raise ValueError(
                "live source namespace (or name) must be non-empty without ':', '/', or '\\'."
            )
        return self


class VaultConfig(BaseModel):
    """Top-level configuration stored in `.yourcontext/config.toml`."""

    raw_mode: RawMode = "hardlink"
    llm: LlmConfig = Field(default_factory=LlmConfig)
    triage: TriageConfig = Field(default_factory=TriageConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    live_sources: list[LiveSourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_namespaces(self) -> VaultConfig:
        namespaces = [source.effective_namespace for source in self.live_sources]
        if len(set(namespaces)) != len(namespaces):
            raise ValueError("live_sources must have unique namespaces.")
        return self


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
    # TOML has no null, so unset optional fields are omitted.
    data = config.model_dump(mode="python", exclude_none=True)
    if not config.live_sources:
        # A literal `live_sources = []` would make a hand-appended `[[live_sources]]` invalid TOML.
        data.pop("live_sources", None)
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
