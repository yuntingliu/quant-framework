"""Unit tests for redaction helpers."""
from __future__ import annotations

from apps.api.services.comparison import redact_obj, redact_text


def test_redaction_removes_sensitive_keys_tokens_and_paths():
    obj = {
        "token": "abc123",
        "path": "C:\\Users\\x\\secret.txt",
        "msg": "Bearer sk-test123456789012345",
        "gemini": "key AIzaSyDummyKeyValueForRedactionTest12345 and AQ.Ab8R_DummyKeyValue1234567890",
        "nested": {"api_key": "key-1", "items": [{"password": "pw"}, "ok"]},
    }
    r = redact_obj(obj)
    assert r["token"] == "<redacted>"
    assert r["path"] == "<abs-path>"
    assert r["msg"] == "Bearer <redacted>"
    assert r["gemini"] == "key <redacted> and <redacted>"
    assert r["nested"]["api_key"] == "<redacted>"
    assert r["nested"]["items"][0]["password"] == "<redacted>"
    assert r["nested"]["items"][1] == "ok"


def test_redaction_keeps_relative_paths_api_routes_urls_digests_and_token_counts():
    assert redact_text("results/main/equity.csv") == "results/main/equity.csv"
    assert redact_text("/api/backtests/jobs/{arg}/wait") == "/api/backtests/jobs/{arg}/wait"
    assert redact_text("https://api.deepseek.com/v1") == "https://api.deepseek.com/v1"
    digest = "a" * 64
    commit = "b" * 40
    obj = {
        "tokens": 1200,
        "usage": {"total_tokens": 900},
        "token": "abc",
        "initial_data_hash": digest,
        "task_version": digest,
        "evidence_sha256": digest,
        "permissions_sha256": digest,
        "assets_sha256": digest,
        "git_commit": commit,
    }
    r = redact_obj(obj)
    assert r["tokens"] == 1200
    assert r["usage"]["total_tokens"] == 900
    assert r["token"] == "<redacted>"
    for key in ("initial_data_hash", "task_version", "evidence_sha256", "permissions_sha256", "assets_sha256"):
        assert r[key] == digest
    assert r["git_commit"] == commit
