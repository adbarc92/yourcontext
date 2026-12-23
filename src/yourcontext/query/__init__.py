"""Surgical read-only query engine for yourcontext and legacy ctxvault vaults."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# `yourcontext.index` imports `yourcontext.query.scanner`, so bind the module (resolvable while
# partially initialised) instead of its names to stay import-order safe.
from yourcontext import index as _search_index
from yourcontext.config import LlmConfig, load_config
from yourcontext.llm import LlmClientError
from yourcontext.query.render import RenderedQueryOutputs, render_and_write_outputs
from yourcontext.query.scanner import ScanResult, scan_vault
from yourcontext.query.scoring import score_and_extract
from yourcontext.query.spec import (
    QuerySpec,
    build_cli_query_spec,
    load_query_spec,
    render_starter_spec_yaml,
)
from yourcontext.query.synthesize import synthesize_matches
from yourcontext.security import validate_loopback_url
from yourcontext.vault import resolve_existing_vault_paths

__all__ = [
    "QueryRunResult",
    "QuerySpec",
    "build_cli_query_spec",
    "load_query_spec",
    "render_starter_spec_yaml",
    "run_query",
]


@dataclass(frozen=True)
class QueryRunResult:
    """Summary metrics, output paths, and LLM status returned by `run_query`."""

    slug: str
    vault_root: Path
    outputs: RenderedQueryOutputs
    docs_scanned: int
    units_scanned: int
    docs_matched: int
    claims_matched: int
    duplicates_collapsed: int
    local_llm_used: bool
    local_llm_model: str | None
    fallback_reason: str | None


def load_scan_from_index(vault_dir: Path, spec: QuerySpec) -> ScanResult | None:
    """Load a `ScanResult` from the persistent search index, or `None` if unusable."""
    return _search_index.load_scan_from_index(vault_dir, spec)


def _sync_search_index(vault_root: Path) -> None:
    with _search_index.SearchIndex(vault_root) as index:
        index.sync()


def run_query(
    vault_dir: Path,
    spec: QuerySpec,
    *,
    out_dir: Path | None = None,
    use_local_llm: bool = False,
    base_url: str | None = None,
    model: str | None = None,
    allow_llm_fallback: bool = False,
) -> QueryRunResult:
    """Execute a read-only surgical query across a vault and write private/share-safe outputs."""
    if not vault_dir.is_dir():
        raise FileNotFoundError(f"Vault directory not found: {vault_dir}")

    paths = resolve_existing_vault_paths(vault_dir)
    if base_url is not None:
        validate_loopback_url(base_url)

    resolved_out_dir = (
        out_dir if out_dir is not None else paths.review_dir / "extracts" / spec.slug
    )
    target_out_dir = resolved_out_dir.resolve()
    protected_dirs = (
        paths.raw_assets_dir.parent,
        paths.archive_dir,
        paths.context_dir,
        paths.exports_dir,
        paths.root / ".yourcontext",
        paths.root / ".ctxvault",
    )
    for protected in protected_dirs:
        resolved_protected = protected.resolve()
        if target_out_dir.is_relative_to(resolved_protected):
            raise ValueError(
                f"Refusing to write query outputs inside read-only vault directory: "
                f"{resolved_protected}"
            )

    llm_enabled = use_local_llm or spec.synthesis.enabled
    llm_config: LlmConfig | None = None
    if llm_enabled:
        base_llm = (
            load_config(paths.config_path).llm if paths.config_path.is_file() else LlmConfig()
        )
        resolved_url = validate_loopback_url(
            base_url if base_url is not None else base_llm.base_url
        )
        resolved_model = model if model is not None else base_llm.model
        llm_config = LlmConfig(
            base_url=resolved_url,
            model=resolved_model,
            max_context_tokens=base_llm.max_context_tokens,
            output_reserve_tokens=base_llm.output_reserve_tokens,
            timeout_seconds=base_llm.timeout_seconds,
        )

    scan: ScanResult | None = None
    if (paths.meta_dir / "search.sqlite").is_file():
        try:
            _sync_search_index(paths.root)
            scan = load_scan_from_index(paths.root, spec)
        except Exception:
            scan = None
    if scan is None:
        scan = scan_vault(paths.root, spec)
    match_set = score_and_extract(scan, spec)

    synthesis_markdown: str | None = None
    local_llm_used = False
    local_llm_model: str | None = None
    fallback_reason: str | None = None

    if llm_config is not None and (match_set.matched_docs or match_set.matched_claims):
        try:
            synthesis_markdown, local_llm_model = synthesize_matches(match_set, spec, llm_config)
            local_llm_used = bool(synthesis_markdown.strip())
            if not local_llm_used:
                local_llm_model = None
        except LlmClientError as exc:
            if not allow_llm_fallback:
                raise
            fallback_reason = str(exc)
            synthesis_markdown = None
            local_llm_used = False
            local_llm_model = None

    outputs = render_and_write_outputs(
        match_set,
        scan,
        spec,
        resolved_out_dir,
        synthesis_markdown=synthesis_markdown,
        local_llm_model=local_llm_model,
    )

    return QueryRunResult(
        slug=spec.slug,
        vault_root=paths.root,
        outputs=outputs,
        docs_scanned=scan.docs_scanned,
        units_scanned=scan.units_scanned,
        docs_matched=len(match_set.matched_docs),
        claims_matched=len(match_set.matched_claims),
        duplicates_collapsed=match_set.duplicates_collapsed,
        local_llm_used=local_llm_used,
        local_llm_model=local_llm_model,
        fallback_reason=fallback_reason,
    )
