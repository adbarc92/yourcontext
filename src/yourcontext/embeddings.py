"""Loopback-only local OpenAI-compatible embeddings client and fast vector utilities."""

from __future__ import annotations

import math
import re
import sys
import threading
from array import array
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import httpx

from yourcontext.llm import LlmClientError
from yourcontext.security import create_local_http_client, validate_loopback_url

DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"

_EMBED_MODEL_HINTS: tuple[str, ...] = ("embed", "bge", "nomic", "minilm", "e5")
_YM_RE = re.compile(r"^(\d{4})-(\d{2})")


class EmbeddingClientError(LlmClientError):
    """Raised when a local embedding server call fails or returns an invalid payload."""


def pack_vector(vec: Sequence[float]) -> tuple[bytes, float]:
    """Pack a float vector into a little-endian float32 BLOB and return `(blob, l2_norm)`."""
    if not vec:
        return b"", 0.0
    arr = array("f", vec)
    norm = math.sqrt(float(math.sumprod(arr, arr)))
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes(), norm


def unpack_vector(blob: bytes) -> array[float]:
    """Unpack a little-endian float32 BLOB into an `array('f')`."""
    arr = array("f")
    if not blob:
        return arr
    arr.frombytes(blob)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def vector_view(blob: bytes) -> Sequence[float]:
    """Read a float32 BLOB in place on little-endian hosts, unpacking a copy elsewhere."""
    # `memoryview.cast` rejects zero-length views.
    if blob and sys.byteorder == "little":
        return memoryview(blob).cast("f")
    return unpack_vector(blob)


def cosine_similarity(
    query_vec: Sequence[float],
    blob: bytes,
    norm: float,
    *,
    query_norm: float | None = None,
) -> float:
    """Compute cosine similarity between *query_vec* and a float32 BLOB."""
    if not query_vec or len(blob) != 4 * len(query_vec) or norm <= 0.0:
        return 0.0
    q_norm = (
        math.sqrt(float(math.sumprod(query_vec, query_vec)))
        if query_norm is None
        else query_norm
    )
    if q_norm <= 0.0:
        return 0.0
    dot = float(math.sumprod(query_vec, vector_view(blob)))
    sim = dot / (q_norm * norm)
    return max(-1.0, min(1.0, sim))


def pack_vector_int8(vec: Sequence[float]) -> tuple[bytes, float, float]:
    """Quantize a float vector to signed int8 BLOB, returning `(blob, scale, l2_norm)`."""
    if not vec:
        return b"", 0.0, 0.0
    norm = math.sqrt(float(math.sumprod(vec, vec)))
    max_abs = max(abs(x) for x in vec)
    if max_abs <= 0.0 or norm <= 0.0:
        return bytes(len(vec)), 0.0, 0.0
    scale = max_abs / 127.0
    inv_scale = 127.0 / max_abs
    quantized = array("b", (max(-127, min(127, int(round(x * inv_scale)))) for x in vec))
    return quantized.tobytes(), scale, norm


def cosine_similarity_int8(
    query_vec: Sequence[float],
    blob: bytes,
    scale: float,
    norm: float,
    *,
    query_norm: float | None = None,
) -> float:
    """Compute cosine similarity between *query_vec* and a quantized int8 BLOB."""
    if not query_vec or not blob or scale <= 0.0 or norm <= 0.0:
        return 0.0
    q_norm = (
        math.sqrt(float(math.sumprod(query_vec, query_vec)))
        if query_norm is None
        else query_norm
    )
    if q_norm <= 0.0:
        return 0.0
    arr = array("b")
    arr.frombytes(blob)
    if len(arr) != len(query_vec):
        return 0.0
    dot = float(math.sumprod(query_vec, arr)) * scale
    sim = dot / (q_norm * norm)
    return max(-1.0, min(1.0, sim))


def _parse_ym(value: str) -> tuple[int, int] | None:
    match = _YM_RE.match(value.strip())
    if match is None:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    if not (1 <= month <= 12):
        return None
    return year, month


def recency_boost(
    updated_at: str,
    *,
    reference_ym: str | None = None,
    half_life_months: float = 12.0,
) -> float:
    """Return a smooth exponential recency score in `[0.0, 1.0]` based on `YYYY-MM` age."""
    if half_life_months <= 0.0:
        raise ValueError("half_life_months must be > 0")
    doc_ym = _parse_ym(updated_at)
    if doc_ym is None:
        return 0.0
    if reference_ym is not None:
        ref_ym = _parse_ym(reference_ym)
        if ref_ym is None:
            raise ValueError(f"Invalid reference_ym {reference_ym!r}; expected YYYY-MM.")
    else:
        now = datetime.now(UTC)
        ref_ym = (now.year, now.month)

    age_months = max(0, (ref_ym[0] - doc_ym[0]) * 12 + (ref_ym[1] - doc_ym[1]))
    score = math.exp(-math.log(2.0) * (age_months / half_life_months))
    return max(0.0, min(1.0, score))


class LocalEmbeddingClient:
    """Loopback-locked OpenAI-compatible local `/embeddings` client."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        model: str | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.base_url = validate_loopback_url(base_url)
        self._configured_model = model.strip() if model is not None else None
        self._resolved_model: str | None = None
        self._model_lock = threading.Lock()
        self._client = create_local_http_client(self.base_url, timeout_seconds=timeout_seconds)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> LocalEmbeddingClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def resolve_model(self) -> str:
        """Resolve the embedding model ID, preferring embedding models from `/models`."""
        with self._model_lock:
            if self._resolved_model is not None:
                return self._resolved_model
            if self._configured_model and self._configured_model.lower() != "auto":
                self._resolved_model = self._configured_model
                return self._resolved_model

            try:
                resp = self._client.get("/models")
                resp.raise_for_status()
                payload = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise EmbeddingClientError(
                    f"Failed to query local /models endpoint: {exc}"
                ) from exc

            data = payload.get("data") if isinstance(payload, dict) else None
            model_ids: list[str] = []
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                        model_ids.append(item["id"])

            if not model_ids:
                raise EmbeddingClientError(
                    "No models are currently loaded on the local embedding server."
                )

            for mid in model_ids:
                lowered = mid.lower()
                if any(hint in lowered for hint in _EMBED_MODEL_HINTS):
                    self._resolved_model = mid
                    return self._resolved_model

            self._resolved_model = model_ids[0]
            return self._resolved_model

    def embed_texts(
        self,
        texts: Sequence[str],
        *,
        batch_size: int = 32,
    ) -> list[list[float]]:
        """Embed *texts* in batches via `POST <base_url>/embeddings`."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if not texts:
            return []

        model_id = self.resolve_model()
        all_vectors: list[list[float]] = []

        for offset in range(0, len(texts), batch_size):
            batch = list(texts[offset : offset + batch_size])
            payload: dict[str, Any] = {"model": model_id, "input": batch}
            try:
                resp = self._client.post("/embeddings", json=payload)
                resp.raise_for_status()
                body = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise EmbeddingClientError(f"Local /embeddings request failed: {exc}") from exc

            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list) or len(data) != len(batch):
                raise EmbeddingClientError(
                    "Local /embeddings response missing expected data items."
                )

            indexed_items: list[tuple[int, list[float]]] = []
            for fallback_idx, item in enumerate(data):
                if not isinstance(item, dict):
                    raise EmbeddingClientError("Malformed embedding item in response.")
                raw_vec = item.get("embedding")
                if not isinstance(raw_vec, list) or not raw_vec:
                    raise EmbeddingClientError("Embedding item missing non-empty vector.")
                try:
                    vec = [float(v) for v in raw_vec]
                except (TypeError, ValueError) as exc:
                    raise EmbeddingClientError(
                        "Embedding vector contains non-numeric values."
                    ) from exc
                raw_idx = item.get("index")
                sort_idx = raw_idx if isinstance(raw_idx, int) else fallback_idx
                indexed_items.append((sort_idx, vec))

            indexed_items.sort(key=lambda pair: pair[0])
            all_vectors.extend(vec for _, vec in indexed_items)

        return all_vectors
