"""Loopback-only OpenAI-compatible local LLM client, JSON repair retry, and token chunker."""

from __future__ import annotations

import json
import re
import threading
from types import TracebackType
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from yourcontext.config import LlmConfig
from yourcontext.security import create_local_http_client, validate_loopback_url

TModel = TypeVar("TModel", bound=BaseModel)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", flags=re.DOTALL | re.IGNORECASE)

# Conservative ratio for chunk budgeting so code/JSON/URLs never overflow model context
_CONSERVATIVE_CHARS_PER_TOKEN = 3.0


class LlmClientError(RuntimeError):
    """Raised when a local LLM call fails or returns invalid structured output after retries."""


def _conservative_tokens(text: str) -> int:
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, int(len(stripped) / _CONSERVATIVE_CHARS_PER_TOKEN))


def extract_json_payload(raw_text: str) -> Any:
    """Extract a JSON value from raw LLM text, trying direct JSON parse before fence stripping."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()

    # 1. Try direct JSON parse first so strings containing markdown code fences survive intact
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # 2. Strip outer markdown code fence if the whole response is wrapped
    fence = _CODE_FENCE_RE.search(cleaned)
    if fence:
        fenced_body = fence.group(1).strip()
        try:
            return json.loads(fenced_body)
        except json.JSONDecodeError:
            pass

    # 3. Last resort: extract outermost {...} object
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    raise json.JSONDecodeError("No JSON object found in response", cleaned, 0)


def chunk_text(
    text: str,
    max_chunk_tokens: int,
    overlap_tokens: int = 120,
) -> list[str]:
    """Deterministically split *text* into chunks strictly bounded by *max_chunk_tokens*."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if max_chunk_tokens < 64:
        raise ValueError("max_chunk_tokens must be >= 64")

    max_chars = max(128, int(max_chunk_tokens * _CONSERVATIVE_CHARS_PER_TOKEN))
    overlap_chars = min(max_chars // 4, max(0, int(overlap_tokens * _CONSERVATIVE_CHARS_PER_TOKEN)))

    if _conservative_tokens(cleaned) <= max_chunk_tokens and len(cleaned) <= max_chars:
        return [cleaned]

    pieces: list[str] = []
    for para in cleaned.split("\n\n"):
        p = para.strip()
        if not p:
            continue
        if len(p) <= max_chars:
            pieces.append(p)
            continue
        for line in p.splitlines():
            ln = line.strip()
            if not ln:
                continue
            if len(ln) <= max_chars:
                pieces.append(ln)
            else:
                for offset in range(0, len(ln), max_chars):
                    pieces.append(ln[offset : offset + max_chars])

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if not current:
            current = piece
            continue
        candidate = f"{current}\n\n{piece}"
        if len(candidate) <= max_chars and _conservative_tokens(candidate) <= max_chunk_tokens:
            current = candidate
        else:
            chunks.append(current)
            if overlap_chars > 0:
                tail = current[-overlap_chars:].lstrip()
                with_overlap = f"{tail}\n\n{piece}" if tail else piece
                if (
                    len(with_overlap) <= max_chars
                    and _conservative_tokens(with_overlap) <= max_chunk_tokens
                ):
                    current = with_overlap
                else:
                    current = piece
            else:
                current = piece

    if current:
        chunks.append(current)
    return chunks


class LocalLlmClient:
    """Loopback-locked OpenAI-compatible chat completions client."""

    def __init__(self, config: LlmConfig) -> None:
        self.config = config
        self.base_url = validate_loopback_url(config.base_url)
        self._client = create_local_http_client(
            self.base_url, timeout_seconds=config.timeout_seconds
        )
        self._resolved_model: str | None = None
        self._model_lock = threading.Lock()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> LocalLlmClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def resolve_model(self) -> str:
        """Resolve configured model ID (querying `/models` when set to `auto`)."""
        with self._model_lock:
            if self._resolved_model is not None:
                return self._resolved_model
            if self.config.model != "auto":
                self._resolved_model = self.config.model
                return self._resolved_model
            try:
                resp = self._client.get("/models")
                resp.raise_for_status()
                payload = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise LlmClientError(f"Failed to query local /models endpoint: {exc}") from exc

            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                        self._resolved_model = item["id"]
                        return self._resolved_model
            raise LlmClientError("No models are currently loaded on the local LLM server.")

    def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int | None = None,
        temperature: float = 0.0,
    ) -> str:
        """Send a chat completion request to the local loopback server and return message text."""
        model_id = self.resolve_model()
        payload: dict[str, Any] = {
            "model": model_id,
            "temperature": temperature,
            "max_tokens": max_tokens or self.config.output_reserve_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = self._client.post("/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LlmClientError(f"Local chat completion failed: {exc}") from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LlmClientError("Local LLM response missing choices[0].")
        if choices[0].get("finish_reason") == "length":
            raise LlmClientError("Local LLM response truncated (finish_reason='length').")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise LlmClientError("Local LLM response missing string message.content.")
        return content

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_model: type[TModel],
        *,
        max_tokens: int | None = None,
        retries: int = 1,
    ) -> TModel:
        """Request strict JSON matching *schema_model*, with bounded validation repair retry."""
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        model_id = self.resolve_model()
        last_error = "unknown error"

        for attempt in range(retries + 1):
            payload: dict[str, Any] = {
                "model": model_id,
                "temperature": 0.0,
                "max_tokens": max_tokens or self.config.output_reserve_tokens,
                "messages": messages,
            }
            try:
                resp = self._client.post("/chat/completions", json=payload)
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise LlmClientError(f"Local chat completion failed: {exc}") from exc

            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise LlmClientError("Local LLM response missing choices[0].")
            msg = choices[0].get("message")
            raw_content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(raw_content, str):
                raw_content = ""

            try:
                parsed = extract_json_payload(raw_content)
                return schema_model.model_validate(parsed)
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                last_error = str(exc)
                if attempt < retries:
                    # Clip retry feedback so attempt 2 stays strictly inside context budget
                    clipped_reply = raw_content[:1000]
                    clipped_err = last_error[:500]
                    messages = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                        {"role": "assistant", "content": clipped_reply},
                        {
                            "role": "user",
                            "content": (
                                "Your previous reply failed JSON/schema validation:\n"
                                f"{clipped_err}\n\n"
                                "Return ONLY valid JSON matching the requested schema."
                            ),
                        },
                    ]

        raise LlmClientError(
            f"Local LLM output failed validation after {retries + 1} attempts: {last_error}"
        )
