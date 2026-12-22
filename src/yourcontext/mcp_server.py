"""Zero-dependency local MCP JSON-RPC 2.0 firewall server over stdio."""

from __future__ import annotations

import importlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from yourcontext.models import SignalTier, slugify
from yourcontext.privacy_firewall import FirewallResult, PrivacyFirewall, hash_query
from yourcontext.query.scanner import scan_vault
from yourcontext.query.scoring import score_and_extract
from yourcontext.query.spec import (
    QueryExtraction,
    QueryMatching,
    QueryScope,
    QueryScoring,
    QuerySpec,
    WeightedTerm,
)
from yourcontext.vault import resolve_existing_vault_paths

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO: dict[str, str] = {
    "name": "yourcontext-firewall",
    "version": "0.2.0",
}
SERVER_CAPABILITIES: dict[str, Any] = {"tools": {}}

_VALID_TIERS: frozenset[str] = frozenset({"A", "B", "C"})
_MIN_MAX_BYTES = 64
_MAX_MAX_BYTES = 65536
_TOKEN_SPLIT_RE = re.compile(r"\s+")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_context",
        "description": (
            "Search the local vault read-only and return privacy-scrubbed context snippets. "
            "Never returns raw archive paths, secrets, emails, or unaliased sensitive terms."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query keywords or phrase.",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 15,
                    "default": 8,
                    "description": "Maximum number of matched documents to return (1-15).",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": _MIN_MAX_BYTES,
                    "maximum": _MAX_MAX_BYTES,
                    "default": 12000,
                    "description": "Strict UTF-8 byte budget for the scrubbed response.",
                },
                "tiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["A", "B", "C"]},
                    "description": "Optional signal tiers to search (default: ['A', 'B']).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_profile",
        "description": (
            "Return a privacy-scrubbed, share-safe summary of the vault owner's expertise "
            "and interests profile."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_bytes": {
                    "type": "integer",
                    "minimum": _MIN_MAX_BYTES,
                    "maximum": _MAX_MAX_BYTES,
                    "default": 12000,
                    "description": "Strict UTF-8 byte budget for the scrubbed response.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_topic_brief",
        "description": (
            "Return a privacy-scrubbed topic brief combining matching 20_context notes "
            "and top vault search hits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "Topic name or slug to summarize.",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": _MIN_MAX_BYTES,
                    "maximum": _MAX_MAX_BYTES,
                    "default": 12000,
                    "description": "Strict UTF-8 byte budget for the scrubbed response.",
                },
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_context_topics",
        "description": (
            "List available context topic slugs and aggregate vault doc/claim counts "
            "without exposing file paths or private content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in TOOL_DEFINITIONS)


@dataclass
class McpServerContext:
    """Runtime state for an MCP firewall server instance bound to a single vault."""

    vault_dir: Path
    firewall: PrivacyFirewall
    default_max_bytes: int = 12000
    read_only_audit: bool = False

    @classmethod
    def from_vault(
        cls,
        vault_dir: Path,
        *,
        max_bytes: int = 12000,
        read_only_audit: bool = False,
    ) -> McpServerContext:
        """Create a server context with the vault's persisted `AliasMap`."""
        resolved = vault_dir.resolve()
        return cls(
            vault_dir=resolved,
            firewall=PrivacyFirewall.for_vault(resolved),
            default_max_bytes=max_bytes,
            read_only_audit=read_only_audit,
        )


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _parse_int_param(
    args: dict[str, Any],
    key: str,
    *,
    default: int,
    min_value: int,
    max_value: int,
) -> int:
    if key not in args or args[key] is None:
        return default
    raw = args[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"Parameter '{key}' must be an integer.")
    if raw < min_value or raw > max_value:
        raise ValueError(f"Parameter '{key}' must be between {min_value} and {max_value}.")
    return raw


def _parse_tiers_param(args: dict[str, Any]) -> list[SignalTier]:
    if "tiers" not in args or args["tiers"] is None:
        return ["A", "B"]
    raw = args["tiers"]
    if not isinstance(raw, list) or not raw:
        raise ValueError("Parameter 'tiers' must be a non-empty list of tiers ('A', 'B', 'C').")
    tiers: list[SignalTier] = []
    for item in raw:
        if not isinstance(item, str) or item not in _VALID_TIERS:
            raise ValueError(f"Invalid tier {item!r}; expected one of 'A', 'B', 'C'.")
        tier: SignalTier = "A" if item == "A" else ("B" if item == "B" else "C")
        if tier not in tiers:
            tiers.append(tier)
    return tiers


def _coarsen_month(date_str: str | None) -> str:
    if not date_str:
        return "unknown"
    stripped = date_str.strip()
    if len(stripped) >= 7 and stripped[4] == "-":
        return stripped[:7]
    return "unknown"


def _search_via_index(
    vault_dir: Path,
    query: str,
    *,
    max_results: int,
    tiers: list[SignalTier],
) -> list[str] | None:
    """Attempt fast indexed search via `yourcontext.index.SearchIndex` if available."""
    try:
        index_mod = importlib.import_module("yourcontext.index")
    except ImportError:
        return None

    search_index_cls = getattr(index_mod, "SearchIndex", None)
    if search_index_cls is None:
        return None

    try:
        idx = search_index_cls(vault_dir)
        db_path = getattr(idx, "db_path", None)
        if isinstance(db_path, Path) and not db_path.is_file():
            close_fn = getattr(idx, "close", None)
            if callable(close_fn):
                close_fn()
            return None
        search_fn = getattr(idx, "search_fast", None) or getattr(idx, "search", None)
        if not callable(search_fn):
            close_fn = getattr(idx, "close", None)
            if callable(close_fn):
                close_fn()
            return None
        try:
            hits = search_fn(query, limit=max_results, tiers=tiers)
        except TypeError:
            hits = search_fn(query, max_results)
        finally:
            close_fn = getattr(idx, "close", None)
            if callable(close_fn):
                close_fn()
    except Exception:
        return None

    if not hits:
        return []

    sections: list[str] = []
    for i, hit in enumerate(hits[:max_results], start=1):
        title = str(getattr(hit, "title", "") or f"Result {i}")
        tier = str(getattr(hit, "tier", "") or "?")
        date_val = getattr(hit, "updated_at", None) or getattr(hit, "date", None)
        month = _coarsen_month(str(date_val) if date_val is not None else None)
        snippet = str(getattr(hit, "snippet", "") or getattr(hit, "text", "") or "").strip()
        sections.append(f"### [HIT-{i:03d}] {title} (tier={tier}, date={month})\n{snippet}")
    return sections


def _search_via_query_engine(
    vault_dir: Path,
    query: str,
    *,
    max_results: int,
    tiers: list[SignalTier],
) -> list[str]:
    """Run read-only in-memory search via `yourcontext.query` scanner + scorer."""
    tokens = [tok for tok in _TOKEN_SPLIT_RE.split(query.strip()) if tok]
    if not tokens:
        return []

    anchors = [WeightedTerm(term=tok, weight=1.0) for tok in tokens]
    spec = QuerySpec(
        slug=slugify(query) or "mcp-search",
        scope=QueryScope(
            include_context=True,
            include_claims=True,
            include_exports=False,
            tiers=tiers,
        ),
        matching=QueryMatching(
            anchors=anchors,
            min_anchor_hits=1,
            require_all_anchors=False,
        ),
        scoring=QueryScoring(min_score=0.0),
        extraction=QueryExtraction(
            max_docs=max_results,
            max_claims=min(max_results, 10),
            max_excerpts_per_doc=2,
            max_excerpt_chars=1800,
        ),
    )
    scan = scan_vault(vault_dir, spec)
    match_set = score_and_extract(scan, spec)

    sections: list[str] = []
    for matched_doc in match_set.matched_docs[:max_results]:
        doc = matched_doc.doc
        month = _coarsen_month(doc.updated_at or doc.created_at)
        header = (
            f"### {matched_doc.handle} {doc.title} "
            f"(tier={doc.signal_tier}, date={month}, score={matched_doc.best_score:.2f})"
        )
        excerpt_blocks = [ex.text.strip() for ex in matched_doc.excerpts if ex.text.strip()]
        body = "\n\n".join(excerpt_blocks)
        sections.append(f"{header}\n{body}" if body else header)

    if match_set.matched_claims:
        claim_lines = ["### Matched Claims"]
        for matched_claim in match_set.matched_claims:
            claim_lines.append(f"- {matched_claim.handle} {matched_claim.claim.statement.strip()}")
        sections.append("\n".join(claim_lines))

    return sections


def _run_search_sections(
    vault_dir: Path,
    query: str,
    *,
    max_results: int,
    tiers: list[SignalTier],
) -> list[str]:
    indexed = _search_via_index(vault_dir, query, max_results=max_results, tiers=tiers)
    if indexed is not None:
        return indexed
    return _search_via_query_engine(vault_dir, query, max_results=max_results, tiers=tiers)


def _tool_search_context(args: dict[str, Any], ctx: McpServerContext) -> tuple[FirewallResult, str]:
    raw_query = args.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        raise ValueError("Parameter 'query' must be a non-empty string.")
    query = raw_query.strip()
    max_results = _parse_int_param(args, "max_results", default=8, min_value=1, max_value=15)
    max_bytes = _parse_int_param(
        args,
        "max_bytes",
        default=ctx.default_max_bytes,
        min_value=_MIN_MAX_BYTES,
        max_value=_MAX_MAX_BYTES,
    )
    tiers = _parse_tiers_param(args)

    sections = _run_search_sections(
        ctx.vault_dir,
        query,
        max_results=max_results,
        tiers=tiers,
    )
    raw_text = "\n\n".join(sections) if sections else "No matching vault context found."
    return (ctx.firewall.scrub(raw_text, max_bytes=max_bytes), hash_query(query))


def _load_profile_text(vault_dir: Path) -> str:
    try:
        profile_mod = importlib.import_module("yourcontext.profile")
    except ImportError:
        profile_mod = None

    if profile_mod is not None:
        build_fn = getattr(profile_mod, "build_profile", None)
        if callable(build_fn):
            try:
                built = build_fn(vault_dir, write_outputs=False)
                if isinstance(built, str) and built.strip():
                    return built
                for attr in (
                    "share_safe_markdown",
                    "markdown",
                    "text",
                    "summary",
                    "profile_markdown",
                ):
                    val = getattr(built, attr, None)
                    if isinstance(val, str) and val.strip():
                        return val
            except Exception:
                pass

    paths = resolve_existing_vault_paths(vault_dir)
    for candidate in (
        paths.context_dir / "profile.md",
        paths.manual_context_dir / "profile.md",
    ):
        if candidate.is_file():
            content = candidate.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                return content

    return "No profile found in vault context."


def _tool_get_profile(args: dict[str, Any], ctx: McpServerContext) -> tuple[FirewallResult, str]:
    max_bytes = _parse_int_param(
        args,
        "max_bytes",
        default=ctx.default_max_bytes,
        min_value=_MIN_MAX_BYTES,
        max_value=_MAX_MAX_BYTES,
    )
    raw_text = _load_profile_text(ctx.vault_dir)
    return (ctx.firewall.scrub(raw_text, max_bytes=max_bytes), hash_query("get_profile"))


def _tool_get_topic_brief(
    args: dict[str, Any],
    ctx: McpServerContext,
) -> tuple[FirewallResult, str]:
    raw_topic = args.get("topic")
    if not isinstance(raw_topic, str) or not raw_topic.strip():
        raise ValueError("Parameter 'topic' must be a non-empty string.")
    topic = raw_topic.strip()
    max_bytes = _parse_int_param(
        args,
        "max_bytes",
        default=ctx.default_max_bytes,
        min_value=_MIN_MAX_BYTES,
        max_value=_MAX_MAX_BYTES,
    )

    paths = resolve_existing_vault_paths(ctx.vault_dir)
    topic_lower = topic.lower()
    topic_slug = slugify(topic)

    blocks: list[str] = [f"# Topic Brief: {topic}"]

    if paths.context_dir.is_dir():
        matched_notes: list[tuple[str, str]] = []
        for md_file in sorted(paths.context_dir.rglob("*.md")):
            stem_lower = md_file.stem.lower()
            stem_slug = slugify(md_file.stem)
            text = md_file.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                continue
            if (
                topic_lower in stem_lower
                or (topic_slug and topic_slug == stem_slug)
                or topic_lower in text.lower()
            ):
                matched_notes.append((md_file.stem, text))

        if matched_notes:
            blocks.append("## Context Notes")
            for stem, content in matched_notes[:5]:
                blocks.append(f"### {stem}\n{content}")

    search_sections = _run_search_sections(
        ctx.vault_dir,
        topic,
        max_results=5,
        tiers=["A", "B"],
    )
    if search_sections:
        blocks.append("## Related Vault Excerpts")
        blocks.extend(search_sections)

    if len(blocks) == 1:
        blocks.append("No matching context notes or excerpts found for this topic.")

    raw_text = "\n\n".join(blocks)
    return (ctx.firewall.scrub(raw_text, max_bytes=max_bytes), hash_query(topic))


def _tool_list_context_topics(
    args: dict[str, Any],
    ctx: McpServerContext,
) -> tuple[FirewallResult, str]:
    _ = args
    paths = resolve_existing_vault_paths(ctx.vault_dir)

    topic_slugs: list[str] = []
    context_doc_count = 0
    if paths.context_dir.is_dir():
        for md_file in sorted(paths.context_dir.rglob("*.md")):
            context_doc_count += 1
            slug = md_file.stem
            if slug not in topic_slugs:
                topic_slugs.append(slug)

    archive_doc_count = 0
    if paths.archive_dir.is_dir():
        archive_doc_count = sum(1 for _ in paths.archive_dir.rglob("*.md"))

    claim_count = 0
    if paths.claims_path.is_file():
        with paths.claims_path.open("r", encoding="utf-8", errors="replace") as fh:
            claim_count = sum(1 for line in fh if line.strip())

    lines: list[str] = [
        "# Vault Context Topics",
        f"- Context docs: {context_doc_count}",
        f"- Archive docs: {archive_doc_count}",
        f"- Claims: {claim_count}",
        "",
        "## Topics",
    ]
    if topic_slugs:
        lines.extend(f"- {slug}" for slug in topic_slugs)
    else:
        lines.append("- (none)")

    raw_text = "\n".join(lines)
    return (
        ctx.firewall.scrub(raw_text, max_bytes=ctx.default_max_bytes),
        hash_query("list_context_topics"),
    )


def _record_audit(
    ctx: McpServerContext,
    *,
    tool: str,
    query_hash: str,
    result: FirewallResult,
) -> None:
    if ctx.read_only_audit:
        return
    ctx.firewall.audit_log(
        ctx.vault_dir,
        tool=tool,
        query_hash=query_hash,
        bytes_out=result.bytes_out,
        redactions=result.redaction_counts,
        alias_hits=result.alias_hits,
    )


def _handle_tools_call(
    req_id: Any,
    params: Any,
    ctx: McpServerContext,
) -> dict[str, Any]:
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected object.")

    tool_name = params.get("name")
    if not isinstance(tool_name, str) or tool_name not in _TOOL_NAMES:
        return _jsonrpc_error(req_id, -32602, f"Invalid params: unknown tool {tool_name!r}.")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object.")

    try:
        if tool_name == "search_context":
            fw_result, q_hash = _tool_search_context(arguments, ctx)
        elif tool_name == "get_profile":
            fw_result, q_hash = _tool_get_profile(arguments, ctx)
        elif tool_name == "get_topic_brief":
            fw_result, q_hash = _tool_get_topic_brief(arguments, ctx)
        else:
            fw_result, q_hash = _tool_list_context_topics(arguments, ctx)
    except ValueError as exc:
        return _jsonrpc_error(req_id, -32602, f"Invalid params: {exc}")
    except Exception as exc:
        scrubbed_err = ctx.firewall.scrub(f"Tool execution error: {exc}", max_bytes=1024)
        _record_audit(
            ctx,
            tool=tool_name,
            query_hash=hash_query(f"error:{tool_name}"),
            result=scrubbed_err,
        )
        return _jsonrpc_result(
            req_id,
            {
                "content": [{"type": "text", "text": scrubbed_err.scrubbed_text}],
                "isError": True,
            },
        )

    _record_audit(ctx, tool=tool_name, query_hash=q_hash, result=fw_result)
    return _jsonrpc_result(
        req_id,
        {
            "content": [{"type": "text", "text": fw_result.scrubbed_text}],
            "isError": False,
        },
    )


def handle_jsonrpc_message(
    msg: dict[str, Any],
    ctx: McpServerContext,
) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 message and return a response dict or None."""
    if msg.get("jsonrpc") != "2.0":
        return _jsonrpc_error(msg.get("id"), -32600, "Invalid Request: jsonrpc must be '2.0'.")

    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(msg.get("id"), -32600, "Invalid Request: missing method.")

    is_notification = "id" not in msg
    req_id = msg.get("id")

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": SERVER_CAPABILITIES,
                "serverInfo": SERVER_INFO,
            },
        )

    if method in ("notifications/initialized", "initialized"):
        if is_notification:
            return None
        return _jsonrpc_result(req_id, {})

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        return _handle_tools_call(req_id, msg.get("params"), ctx)

    if is_notification:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def serve_mcp_stdio(
    vault_dir: Path,
    *,
    max_bytes: int = 12000,
    read_only_audit: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> None:
    """Run the newline-delimited JSON-RPC 2.0 MCP server loop over stdio."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    ctx = McpServerContext.from_vault(
        vault_dir,
        max_bytes=max_bytes,
        read_only_audit=read_only_audit,
    )
    err_stream.write("yourcontext-firewall MCP server ready\n")
    err_stream.flush()

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            err_stream.write(f"JSON parse error: {exc}\n")
            err_stream.flush()
            resp: dict[str, Any] | None = _jsonrpc_error(None, -32700, "Parse error.")
        else:
            if not isinstance(parsed, dict):
                resp = _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object.")
            else:
                resp = handle_jsonrpc_message(parsed, ctx)

        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()


def generate_client_config(vault_dir: Path) -> dict[str, Any]:
    """Return a ready-to-paste `mcpServers` config snippet for MCP clients."""
    return {
        "mcpServers": {
            "yourcontext": {
                "command": "yourcontext",
                "args": ["mcp", "--vault", str(vault_dir.resolve())],
            }
        }
    }
