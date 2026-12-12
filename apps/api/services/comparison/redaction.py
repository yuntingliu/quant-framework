"""Redaction helpers for persisted comparison trial records."""
from __future__ import annotations

import re
from typing import Any

SENSITIVE_KEYS = {
    "token",
    "access_token",
    "api_key",
    "password",
    "secret",
    "authorization",
    "auth",
    "credential",
    "credentials",
    "connection",
    "connection_file",
    "connectionfile",
}


_PRESERVE_HEX_KEYS = {
    "initial_data_hash",
    "task_version",
    "evidence_sha256",
    "permissions_sha256",
    "assets_sha256",
    "config_fingerprint_sha256",
    "git_commit",
    "commit_sha",
    "head_sha",
}


def redact_text(value: str) -> str:
    """Scrub absolute filesystem paths, bearer tokens, API keys, and long hex secrets."""
    if not isinstance(value, str):
        return value
    text = re.sub(r"[A-Za-z]:\\[^\s\"'<>]+", "<abs-path>", value)
    text = re.sub(r"(?<![:/\w])/(?!api(?:/|$))(?:[^\s\"'<>]+/)+[^\s\"'<>]+", "<abs-path>", text)
    text = re.sub(r"Bearer\s+[^\s]+", "Bearer <redacted>", text, flags=re.IGNORECASE)
    text = re.sub(r"\b[a-fA-F0-9]{32,}\b", "<redacted>", text)
    text = re.sub(r"sk-[A-Za-z0-9]{20,}", "<redacted>", text)
    text = re.sub(r"AIza[0-9A-Za-z\-_]{30,}", "<redacted>", text)
    text = re.sub(r"\bAQ\.[A-Za-z0-9\-_]{20,}", "<redacted>", text)
    return text


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key).lower()
    if lowered in SENSITIVE_KEYS:
        return True
    return any(part in SENSITIVE_KEYS for part in re.split(r"[^a-z0-9]+", lowered) if part)


def redact_obj(obj: Any) -> Any:
    """Recursively redact sensitive fields and paths from a JSON-serializable object."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_sensitive_key(k):
                out[k] = "<redacted>"
            elif str(k) in _PRESERVE_HEX_KEYS and isinstance(v, str):
                out[k] = v
            else:
                out[k] = redact_obj(v)
        return out
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    return obj
