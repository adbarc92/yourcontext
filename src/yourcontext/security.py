"""Loopback-only network guard for yourcontext."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})


class LoopbackError(ValueError):
    """Raised when an endpoint URL is not strictly loopback-only."""


def validate_loopback_url(url: str) -> str:
    """Validate that *url* targets a loopback host over http(s) with no credentials."""
    raw = url.strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise LoopbackError(f"Unsupported scheme {parsed.scheme!r}; only http/https allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise LoopbackError("URL credentials are forbidden for loopback endpoints.")
    if parsed.query or parsed.fragment:
        raise LoopbackError("Query parameters and fragments are forbidden in base_url.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise LoopbackError(f"Invalid port in endpoint URL: {url!r}") from exc
    if not parsed.netloc or parsed.hostname is None:
        raise LoopbackError(f"Invalid endpoint URL: {url!r}")
    host = parsed.hostname.lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise LoopbackError(
            f"Refusing non-loopback host {host!r}; only 127.0.0.1, localhost, or ::1 are permitted."
        )
    return raw.rstrip("/")


def create_local_http_client(
    base_url: str,
    *,
    timeout_seconds: float = 120.0,
) -> httpx.Client:
    """Create an httpx.Client locked to a loopback endpoint with env/proxy inheritance disabled."""
    clean_url = validate_loopback_url(base_url)
    return httpx.Client(
        base_url=clean_url,
        timeout=timeout_seconds,
        trust_env=False,
    )
