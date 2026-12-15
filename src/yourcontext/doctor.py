"""Loopback-only local LLM health check (`yourcontext doctor`)."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from yourcontext.config import LlmConfig, load_config
from yourcontext.security import create_local_http_client, validate_loopback_url
from yourcontext.vault import resolve_vault_paths

_SYNTHETIC_PROBE_PROMPT = (
    "Return ONLY valid JSON matching this exact schema with no extra prose: "
    '{"status": "ok", "items": ["synthetic"]}'
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", flags=re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class DoctorReport:
    """Result of probing a local OpenAI-compatible LLM server."""

    ok: bool
    base_url: str
    available_models: list[str] = field(default_factory=list)
    selected_model: str | None = None
    json_valid: bool = False
    latency_seconds: float | None = None
    completion_tokens: int | None = None
    tokens_per_second: float | None = None
    finish_reason: str | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return None

    return parsed if isinstance(parsed, dict) else None


def _validate_probe_schema(obj: dict[str, Any] | None) -> bool:
    if obj is None:
        return False
    return obj.get("status") == "ok" and isinstance(obj.get("items"), list)


def run_doctor(
    vault_dir: Path | None = None,
    *,
    base_url: str | None = None,
    model: str | None = None,
    timeout_seconds: float | None = None,
) -> DoctorReport:
    """Verify local LLM endpoint reachability, loaded models, JSON compliance, and throughput."""
    llm_cfg = LlmConfig()
    if vault_dir is not None:
        cfg_path = resolve_vault_paths(vault_dir).config_path
        if not cfg_path.is_file():
            raise FileNotFoundError(
                f"Vault not initialized at {resolve_vault_paths(vault_dir).root}. "
                "Run `yourcontext init` first."
            )
        llm_cfg = load_config(cfg_path).llm

    resolved_url = validate_loopback_url(base_url or llm_cfg.base_url)
    requested_model = model or llm_cfg.model
    timeout = timeout_seconds if timeout_seconds is not None else llm_cfg.timeout_seconds
    warnings: list[str] = []

    with create_local_http_client(resolved_url, timeout_seconds=timeout) as client:
        # 1. Query /models
        try:
            models_resp = client.get("/models")
            models_resp.raise_for_status()
            models_json = models_resp.json()
        except httpx.HTTPError as exc:
            return DoctorReport(
                ok=False,
                base_url=resolved_url,
                error=f"Local LLM server unreachable or returned error on GET /models: {exc}",
            )
        except ValueError as exc:
            return DoctorReport(
                ok=False,
                base_url=resolved_url,
                error=f"Invalid JSON from GET /models: {exc}",
            )

        raw_data = models_json.get("data") if isinstance(models_json, dict) else None
        available_models: list[str] = []
        if isinstance(raw_data, list):
            for item in raw_data:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    available_models.append(item["id"])

        if not available_models:
            return DoctorReport(
                ok=False,
                base_url=resolved_url,
                available_models=[],
                error=(
                    "Local server is reachable, but no models are currently loaded "
                    "(load a model in LM Studio / llama-server / Ollama first)."
                ),
            )

        if requested_model == "auto":
            selected_model = available_models[0]
        else:
            selected_model = requested_model
            if selected_model not in available_models:
                warnings.append(
                    f"Configured model '{selected_model}' not listed in /models; attempting anyway."
                )

        # 2. Send a tiny purely synthetic JSON compliance probe
        payload = {
            "model": selected_model,
            "temperature": 0,
            "max_tokens": 128,
            "messages": [
                {"role": "system", "content": "You output strict JSON only."},
                {"role": "user", "content": _SYNTHETIC_PROBE_PROMPT},
            ],
        }
        t0 = time.perf_counter()
        try:
            chat_resp = client.post("/chat/completions", json=payload)
            chat_resp.raise_for_status()
            chat_json = chat_resp.json()
        except httpx.HTTPError as exc:
            return DoctorReport(
                ok=False,
                base_url=resolved_url,
                available_models=available_models,
                selected_model=selected_model,
                warnings=warnings,
                error=f"POST /chat/completions failed: {exc}",
            )
        except ValueError as exc:
            return DoctorReport(
                ok=False,
                base_url=resolved_url,
                available_models=available_models,
                selected_model=selected_model,
                warnings=warnings,
                error=f"Invalid JSON envelope from /chat/completions: {exc}",
            )
        elapsed = max(time.perf_counter() - t0, 1e-6)

    choices = chat_json.get("choices") if isinstance(chat_json, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return DoctorReport(
            ok=False,
            base_url=resolved_url,
            available_models=available_models,
            selected_model=selected_model,
            latency_seconds=elapsed,
            warnings=warnings,
            error="Local server response missing choices[0].",
        )

    first_choice = choices[0]
    finish_reason = (
        str(first_choice["finish_reason"])
        if first_choice.get("finish_reason") is not None
        else None
    )
    if finish_reason == "length":
        warnings.append(
            "Probe response hit finish_reason='length' (truncated); "
            "verify server context length / max_tokens."
        )

    message = first_choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    raw_content = content if isinstance(content, str) else ""

    parsed_obj = _extract_json_object(raw_content)
    json_valid = _validate_probe_schema(parsed_obj)

    usage = chat_json.get("usage") if isinstance(chat_json, dict) else None
    completion_tokens: int | None = None
    tokens_per_second: float | None = None
    if isinstance(usage, dict):
        raw_comp = usage.get("completion_tokens")
        if isinstance(raw_comp, int) and not isinstance(raw_comp, bool):
            completion_tokens = raw_comp
            if completion_tokens > 0:
                tokens_per_second = completion_tokens / elapsed

    if not json_valid:
        return DoctorReport(
            ok=False,
            base_url=resolved_url,
            available_models=available_models,
            selected_model=selected_model,
            json_valid=False,
            latency_seconds=elapsed,
            completion_tokens=completion_tokens,
            tokens_per_second=tokens_per_second,
            finish_reason=finish_reason,
            warnings=warnings,
            error="Model replied, but output did not satisfy the synthetic JSON schema probe.",
        )

    return DoctorReport(
        ok=True,
        base_url=resolved_url,
        available_models=available_models,
        selected_model=selected_model,
        json_valid=True,
        latency_seconds=elapsed,
        completion_tokens=completion_tokens,
        tokens_per_second=tokens_per_second,
        finish_reason=finish_reason,
        warnings=warnings,
        error=None,
    )
