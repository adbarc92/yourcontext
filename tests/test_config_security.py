from pathlib import Path

import pytest

from yourcontext.config import VaultConfig, load_config, save_config
from yourcontext.security import LoopbackError, create_local_http_client, validate_loopback_url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:1234/v1",
        "http://localhost:11434/v1",
        "http://[::1]:8080/v1",
        "https://127.0.0.1:8443/v1",
    ],
)
def test_validate_loopback_url_accepts_loopback(url: str) -> None:
    assert validate_loopback_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.openai.com/v1",
        "http://127.0.0.1.evil.com:1234/v1",
        "http://localhost@evil.com/v1",
        "http://192.168.1.10:1234/v1",
        "http://0.0.0.0:1234/v1",
        "ftp://127.0.0.1:1234/v1",
        "http://127.0.0.1:notaport/v1",
        "http://127.0.0.1:1234/v1?x=1",
        "http://127.0.0.1:1234/v1#frag",
        "not-a-url",
    ],
)
def test_validate_loopback_url_rejects_non_loopback(bad_url: str) -> None:
    with pytest.raises(LoopbackError):
        validate_loopback_url(bad_url)


def test_http_client_ignores_env_proxies_and_cloud_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://evil-proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-proxy.example:8080")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-should-be-ignored")

    with create_local_http_client("http://127.0.0.1:1234/v1", timeout_seconds=5.0) as client:
        assert client._trust_env is False
        assert str(client.base_url).rstrip("/") == "http://127.0.0.1:1234/v1"
        assert "Authorization" not in client.headers


def test_config_round_trip_and_loopback_validation(tmp_path: Path) -> None:
    cfg = VaultConfig()
    cfg_path = tmp_path / "config.toml"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded == cfg

    bad_toml = cfg_path.read_text(encoding="utf-8").replace("127.0.0.1:1234", "api.openai.com")
    cfg_path.write_text(bad_toml, encoding="utf-8")
    with pytest.raises(LoopbackError):
        load_config(cfg_path)
