"""Rate-limit and retry read calls at the RQ provider boundary."""

import os
import re
import threading
import time
from functools import wraps
from types import ModuleType

from alphalab.dataio.errors import DataLoadError, DataValidationError

_lock = threading.Lock()
_next_call = 0.0


def failure_kind(exc):
    status = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    name = type(exc).__name__.lower()
    if (
        status in (401, 403)
        or isinstance(exc, PermissionError)
        or "auth" in name
        or "permission" in name
        or "credential" in name
    ):
        return "credentials"
    if (
        status == 429
        or "ratelimit" in name
        or "too many requests" in str(exc).lower()
    ):
        return "rate_limit"
    if (
        isinstance(exc, (TimeoutError, ConnectionError))
        or status in (408, 502, 503, 504)
        or "timeout" in name
        or "connection" in name
    ):
        return "network"
    return "invalid_request"


def provider_call(call, attempts=3, delay=0.25):
    global _next_call
    for attempt in range(attempts):
        with _lock:
            wait = max(0, _next_call - time.monotonic())
            if wait:
                time.sleep(wait)
            _next_call = time.monotonic() + 0.05
        try:
            return call()
        except DataValidationError:
            raise
        except Exception as exc:
            kind = failure_kind(exc)
            if kind not in {"network", "rate_limit"} or attempt + 1 == attempts:
                message = {
                    "credentials": "Check RQ credentials and permissions",
                    "invalid_request": "Check RQ request parameters or provider configuration",
                    "network": "RQ network unavailable after retries",
                    "rate_limit": "RQ rate limit persisted after retries",
                }[kind]
                raise DataLoadError(message) from exc
            retry_after = getattr(getattr(exc, "response", None), "headers", {}).get(
                "Retry-After", "0"
            )
            seconds = float(retry_after) if str(retry_after).isdecimal() else 0
            time.sleep(max(delay * 2**attempt, min(seconds, 60)))


def guarded_attribute(value):
    if isinstance(value, ModuleType):
        return ProviderNamespace(value)
    if callable(value) and not isinstance(value, type):

        @wraps(value)
        def guarded(*args, **kwargs):
            return provider_call(lambda: value(*args, **kwargs))

        return guarded
    return value


class ProviderNamespace:
    def __init__(self, namespace):
        self.namespace = namespace

    def __getattr__(self, name):
        return guarded_attribute(getattr(self.namespace, name))


def redact_credentials(text):
    for key in ("RQ_USER", "RQ_PASSWORD", "RQ_HOST", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        value = os.environ.get(key)
        if value:
            text = text.replace(value, "<redacted>")
    text = re.sub(r"(?i)bearer\s+[a-z0-9._~+/=-]+", "<redacted>", text)
    text = re.sub(
        r"""(?ix)(?:api[_-]?key|password|token|secret)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;}&]+)""",
        "<redacted>",
        text,
    )
    return re.sub(r"\bsk-[A-Za-z0-9_-]+", "<redacted>", text)
