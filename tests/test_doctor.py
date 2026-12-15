import socket

import pytest

from tests.conftest import MockOpenAIServer
from yourcontext.doctor import run_doctor
from yourcontext.security import LoopbackError


def test_doctor_happy_path_with_usage_metrics(mock_openai_server: MockOpenAIServer) -> None:
    report = run_doctor(base_url=mock_openai_server.base_url, model="auto")
    assert report.ok is True
    assert report.selected_model == "qwen3-14b"
    assert report.json_valid is True
    assert report.completion_tokens == 24
    assert report.tokens_per_second is not None and report.tokens_per_second > 0
    assert report.error is None


def test_doctor_accepts_fenced_json_and_missing_usage(
    mock_openai_server: MockOpenAIServer,
) -> None:
    mock_openai_server.chat_payload = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": '```json\n{"status": "ok", "items": ["a"]}\n```'},
            }
        ]
    }
    report = run_doctor(base_url=mock_openai_server.base_url)
    assert report.ok is True
    assert report.json_valid is True
    assert report.completion_tokens is None
    assert report.tokens_per_second is None


def test_doctor_handles_empty_model_list(mock_openai_server: MockOpenAIServer) -> None:
    mock_openai_server.models_payload = {"data": []}
    report = run_doctor(base_url=mock_openai_server.base_url)
    assert report.ok is False
    assert report.error is not None
    assert "no model" in report.error.lower()


def test_doctor_flags_invalid_json_reply(mock_openai_server: MockOpenAIServer) -> None:
    mock_openai_server.chat_payload = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": "Sorry, I cannot output JSON right now."},
            }
        ]
    }
    report = run_doctor(base_url=mock_openai_server.base_url)
    assert report.ok is False
    assert report.json_valid is False
    assert report.error is not None


def test_doctor_warns_on_length_truncation(mock_openai_server: MockOpenAIServer) -> None:
    mock_openai_server.chat_payload = {
        "choices": [
            {
                "finish_reason": "length",
                "message": {"content": '{"status": "ok", "items": ["synthetic"]}'},
            }
        ],
        "usage": {"completion_tokens": 128},
    }
    report = run_doctor(base_url=mock_openai_server.base_url)
    assert report.finish_reason == "length"
    assert any("truncat" in w.lower() or "length" in w.lower() for w in report.warnings)


def test_doctor_rejects_non_loopback_before_http() -> None:
    with pytest.raises(LoopbackError):
        run_doctor(base_url="https://api.openai.com/v1")


def test_doctor_reports_unreachable_loopback_cleanly() -> None:
    # Reserve and immediately release an ephemeral port so nothing is listening on it
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]

    report = run_doctor(base_url=f"http://127.0.0.1:{unused_port}/v1", timeout_seconds=2.0)
    assert report.ok is False
    assert report.error is not None
