"""Zero-dependency local MCP JSON-RPC 2.0 firewall server over stdio."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TextIO

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from yourcontext.index import _STOPWORDS
from yourcontext.models import SignalTier
from yourcontext.privacy_firewall import FirewallResult, PrivacyFirewall, hash_query
from yourcontext.profile import ProfileOptions, build_profile
from yourcontext.safe_pull import EpistemicRole, SafePullEngine, SafePullResult, classify_atom
from yourcontext.safe_pull.engine import _Tally
from yourcontext.vault import resolve_existing_vault_paths

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO: dict[str, str] = {
    "name": "yourcontext-firewall",
    "version": "0.2.0",
}
SERVER_CAPABILITIES: dict[str, Any] = {"tools": {}}

_NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_ByteLimit = Annotated[int, Field(ge=1, le=65536)]
_ResultLimit = Annotated[int, Field(ge=1, le=15)]
_Facet = Literal["career", "finance", "legal", "health", "personal", "unclassified"]
_Handles = Annotated[list[_NonEmpty], Field(min_length=1)]


class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _SearchWork(_ToolArgs):
    """Search clean work atoms and return scrubbed previews with opaque handles."""

    query: _NonEmpty
    epistemic: list[EpistemicRole] | None = None
    max_results: _ResultLimit = 6
    max_bytes: _ByteLimit = 2500


class _FetchWork(_ToolArgs):
    """Fetch scrubbed work atoms by handle, including permitted neighboring atoms."""

    handles: _Handles
    max_bytes: _ByteLimit = 5000


class _SearchFacet(_SearchWork):
    """Search one explicitly approved compartment. Narrow by epistemic role when possible."""

    compartment: _Facet
    max_results: _ResultLimit = 5


class _FetchFacet(_ToolArgs):
    """Fetch only the requested handles from one explicitly approved compartment."""

    compartment: _Facet
    handles: _Handles
    query: _NonEmpty | None = None
    epistemic: list[EpistemicRole] | None = None
    mode: Literal["auto", "scrubbed", "distill"] = "auto"
    max_bytes: _ByteLimit = 3000


class _LegacyRequest(_ToolArgs):
    max_bytes: _ByteLimit = 5000


class _SearchContext(_LegacyRequest):
    """Search work only. Legacy tiers are accepted for compatibility."""

    query: _NonEmpty
    max_results: _ResultLimit = 6
    max_bytes: _ByteLimit = 2500
    tiers: Annotated[list[SignalTier], Field(min_length=1)] | None = None


class _GetProfile(_LegacyRequest):
    """Build a share-safe expertise profile from clean work evidence."""


class _GetTopicBrief(_LegacyRequest):
    """Summarize matching work context notes and related scrubbed work excerpts."""

    topic: _NonEmpty


class _ListContextTopics(_ToolArgs):
    """List clean work topics, aggregate compartment and role counts, and claim count."""


class _RouteTopics(_ToolArgs):
    """Start here: compact map of clean work notes, slices and live sources, under 8 KB."""

    query: str | None = None
    max_bytes: Annotated[int, Field(ge=1, le=8192)] = 8192


_TOOLS: dict[str, type[_ToolArgs]] = {
    "search_work": _SearchWork,
    "fetch_work": _FetchWork,
    "search_facet": _SearchFacet,
    "fetch_facet": _FetchFacet,
    "search_context": _SearchContext,
    "get_profile": _GetProfile,
    "get_topic_brief": _GetTopicBrief,
    "list_context_topics": _ListContextTopics,
    "route_topics": _RouteTopics,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {"name": name, "description": model.__doc__, "inputSchema": model.model_json_schema()}
    for name, model in _TOOLS.items()
]


@dataclass
class McpServerContext:
    """Runtime state for an MCP firewall server instance bound to a single vault."""

    vault_dir: Path
    engine: SafePullEngine
    default_max_bytes: int = 12000

    @property
    def firewall(self) -> PrivacyFirewall:
        # The engine replaces its firewall when the alias file's (mtime_ns, size) changes.
        return self.engine._firewall

    @property
    def read_only_audit(self) -> bool:
        return self.engine.read_only_audit

    @classmethod
    def from_vault(
        cls,
        vault_dir: Path,
        *,
        max_bytes: int = 12000,
        read_only_audit: bool = False,
    ) -> McpServerContext:
        resolved = vault_dir.resolve()
        engine = SafePullEngine(resolved, read_only_audit=read_only_audit)
        return cls(resolved, engine, max_bytes)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_get_profile(ctx: McpServerContext, max_bytes: int) -> FirewallResult:
    ctx.engine._prepare()
    cap = min(max_bytes, ctx.engine.policy.budgets.max_fetch_bytes)
    profile = build_profile(
        ctx.vault_dir,
        options=ProfileOptions(work_only=True, max_share_safe_bytes=cap),
        write_outputs=False,
    )
    return ctx.firewall.scrub(profile.share_safe_markdown, max_bytes=cap)


def _tool_get_topic_brief(ctx: McpServerContext, topic: str, max_bytes: int) -> FirewallResult:
    engine = ctx.engine
    words = [w for w in re.findall(r"\w+", topic.casefold()) if w not in _STOPWORDS]
    # Drop wildcard punctuation before FTS and verify whole words before emitting text.
    query = " ".join(words)
    result = engine.search_work(query, max_bytes=max_bytes)
    cap = min(max_bytes, engine.policy.budgets.max_fetch_bytes)
    index = engine._index
    hits = set(result.handles)
    terms = set(words)
    # The context index already strips YAML and yourcontext markers. Include notes
    # outside the top search previews, subject to the same scrub and session gates.
    notes: list[str] = []
    excerpts: list[str] = []
    tally = _Tally()
    candidates = index.search_atoms(query, compartment="work")
    for atom in candidates:
        if atom.layer == "context":
            if len(notes) >= 5:
                continue
            target = notes
        elif atom.handle in hits:
            target = excerpts
        else:
            continue
        if terms.isdisjoint(re.findall(r"\w+", atom.text.casefold())):
            continue
        item = engine._evaluate(atom, "work", tally, epistemic=None, max_bytes=cap)
        # search_work already charged returned handles against this session.
        if item is None or (atom.handle not in hits and not engine._charge(item)):
            continue
        target.append(item.text)
        tally.absorb(item)

    blocks = ["# Topic Brief"]
    if notes:
        blocks.extend(["## Context Notes", *notes])
    if excerpts:
        blocks.extend(["## Related Vault Excerpts", *excerpts])
    if not notes and not excerpts:
        blocks.append("No matching work context found.")
    output = ctx.firewall.scrub("\n\n".join(blocks), max_bytes=cap)
    return _combine_counts(output, tally.redactions, tally.alias_hits)


def _tool_list_context_topics(ctx: McpServerContext) -> FirewallResult:
    result = ctx.engine.list_work_topics()
    paths = resolve_existing_vault_paths(ctx.vault_dir)
    count = 0
    if paths.claims_path.is_file():
        with paths.claims_path.open(encoding="utf-8", errors="replace") as fh:
            count = sum(1 for line in fh if line.strip())

    lines = [f"Claims: {count}"]
    for line in result.text.splitlines():
        if line.startswith("- "):
            # Even an entirely clean note can have a sensitive filename.
            slug = line[2:].rsplit(" (", 1)[0]
            label = classify_atom(
                slug.replace("-", " ").replace("_", " "),
                relpath=f"20_context/{slug}.md",
                layer="context",
                policy=ctx.engine.policy,
            )
            if label.domain_compartment != "work" or label.psych_shield != "NONE":
                continue
        lines.append(line)
    cap = min(ctx.default_max_bytes, ctx.engine.policy.budgets.max_search_bytes)
    return ctx.firewall.scrub("\n".join(lines), max_bytes=cap)


def _combine_counts(
    output: FirewallResult, redactions: dict[str, int], alias_hits: int
) -> FirewallResult:
    counts = dict(output.redaction_counts)
    for key, count in redactions.items():
        counts[key] = counts.get(key, 0) + count
    return output._replace(redaction_counts=counts, alias_hits=output.alias_hits + alias_hits)


def _legacy_tool(
    args: _LegacyRequest | _ListContextTopics, ctx: McpServerContext
) -> tuple[FirewallResult, str]:
    # Audit the final response once under the MCP name. The engine's separate QID
    # budget retains its original persistence mode for the entire stdio session.
    engine = ctx.engine
    audit_disabled = engine.read_only_audit
    engine.read_only_audit = True
    try:
        if isinstance(args, _ListContextTopics):
            return _tool_list_context_topics(ctx), "list_context_topics"
        cap = args.max_bytes
        if "max_bytes" not in args.model_fields_set:
            cap = min(cap, ctx.default_max_bytes)
        if isinstance(args, _GetProfile):
            return _tool_get_profile(ctx, cap), "get_profile"
        if isinstance(args, _GetTopicBrief):
            return _tool_get_topic_brief(ctx, args.topic, cap), args.topic
        if isinstance(args, _SearchContext):
            result = engine.search_work(args.query, max_results=args.max_results, max_bytes=cap)
            return ctx.firewall.scrub(result.text, max_bytes=cap), args.query
        raise ValueError("Unsupported tool")
    finally:
        engine.read_only_audit = audit_disabled


def _call_tool(name: str, args: _ToolArgs, ctx: McpServerContext) -> tuple[str, bool]:
    engine = ctx.engine
    result: SafePullResult
    if isinstance(args, _SearchFacet):
        result = engine.search_facet(**args.model_dump())
    elif isinstance(args, _SearchWork):
        result = engine.search_work(**args.model_dump())
    elif isinstance(args, _FetchWork):
        result = engine.fetch_work(**args.model_dump())
    elif isinstance(args, _FetchFacet):
        result = engine.fetch_facet(**args.model_dump())
    elif isinstance(args, _RouteTopics):
        result = engine.route_topics(query=args.query, max_bytes=args.max_bytes)
    elif isinstance(args, (_LegacyRequest, _ListContextTopics)):
        output, key = _legacy_tool(args, ctx)
        _record_audit(ctx, name, key, output)
        return output.scrubbed_text, False
    else:
        raise ValueError("Unsupported tool")
    return result.text, result.error is not None


def _record_audit(ctx: McpServerContext, name: str, key: str, output: FirewallResult) -> None:
    if not ctx.read_only_audit:
        ctx.firewall.audit_log(
            ctx.vault_dir,
            tool=name,
            query_hash=hash_query(key),
            bytes_out=output.bytes_out,
            redactions=output.redaction_counts,
            alias_hits=output.alias_hits,
        )


def _handle_tools_call(
    req_id: Any,
    params: Any,
    ctx: McpServerContext,
) -> dict[str, Any]:
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected object.")

    name = params.get("name")
    if not isinstance(name, str) or name not in _TOOLS:
        return _jsonrpc_error(req_id, -32602, "Invalid params: unknown tool.")
    try:
        args = _TOOLS[name].model_validate(params.get("arguments", {}))
    except ValidationError:
        return _jsonrpc_error(req_id, -32602, f"Invalid parameters for {name}.")

    try:
        text, failed = _call_tool(name, args, ctx)
    except Exception:
        # Index, policy and parsing errors can contain private paths or source text.
        error = ctx.firewall.scrub("Tool execution failed.", max_bytes=1024)
        _record_audit(ctx, name, f"error:{name}", error)
        text, failed = error.scrubbed_text, True

    return _jsonrpc_result(
        req_id,
        {"content": [{"type": "text", "text": text}], "isError": failed},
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

    try:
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
    finally:
        ctx.engine.close()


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
