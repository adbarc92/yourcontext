"""Auto-detect OpenAI-compatible local LLM runners listening on loopback ports."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from yourcontext.security import LoopbackError, create_local_http_client, validate_loopback_url

DEFAULT_LOCAL_RUNNERS: tuple[tuple[str, str], ...] = (
    ("LM Studio", "http://127.0.0.1:1234/v1"),
    ("Ollama", "http://127.0.0.1:11434/v1"),
    ("llama-server", "http://127.0.0.1:8080/v1"),
)


@dataclass(frozen=True)
class DetectedRunner:
    """A reachable local runner and the models it currently reports as loaded."""

    name: str
    base_url: str
    models: list[str]
    default_model: str | None


def _parse_model_ids(payload: Any) -> list[str]:
    """Extract model ids from an OpenAI-style `GET /models` response body."""
    raw_data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_data, list):
        return []
    models: list[str] = []
    for item in raw_data:
        if isinstance(item, dict):
            model_id = item.get("id")
            if isinstance(model_id, str) and model_id and model_id not in models:
                models.append(model_id)
    return models


def _probe_runner(name: str, base_url: str, timeout_seconds: float) -> DetectedRunner | None:
    """Probe one candidate; return None if it is invalid, unreachable, or not OpenAI-like."""
    try:
        clean_url = validate_loopback_url(base_url)
    except LoopbackError:
        return None
    try:
        with create_local_http_client(clean_url, timeout_seconds=timeout_seconds) as client:
            response = client.get("/models")
            response.raise_for_status()
            payload: Any = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict) or "data" not in payload:
        return None
    models = _parse_model_ids(payload)
    return DetectedRunner(
        name=name,
        base_url=clean_url,
        models=models,
        default_model=models[0] if models else None,
    )


def detect_local_runners(
    *,
    candidates: Sequence[tuple[str, str]] = DEFAULT_LOCAL_RUNNERS,
    timeout_seconds: float = 1.5,
) -> list[DetectedRunner]:
    """Return every reachable loopback runner among *candidates*, in candidate order.

    Only loopback URLs are probed (non-loopback candidates are skipped), proxies and
    environment settings are ignored, and failures never raise.
    """
    found: list[DetectedRunner] = []
    for name, base_url in candidates:
        runner = _probe_runner(name, base_url, timeout_seconds)
        if runner is not None:
            found.append(runner)
    return found
