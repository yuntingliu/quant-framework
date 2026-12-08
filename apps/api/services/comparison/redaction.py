import re
from typing import Any

SENSITIVE_KEYS = {"token", "access_token", "api_key", "password", "secret", "authorization", "auth", "credential", "credentials", "connection", "connection_file", "connectionfile"}

# Fingerprint fields: integrity identifiers, NOT secrets and NOT local paths; preserved.
FINGERPRINT_KEYS = {"sha256", "sha1", "sha512", "sha384", "md5", "commit", "fingerprint", "digest", "hash"}
# Validated route templates start with /api/ and are not local paths; preserved.
ROUTE_PREFIX = "/api/"


def redact_text(s: str) -> str:
    if not isinstance(s, str):
        return s
    # protect validated route templates (/api/...) from absolute-path redaction
    routes: list = []

    def _stash(match) -> str:
        routes.append(match.group(0))
        return "\x00route%d\x00" % (len(routes) - 1)

    s = re.sub(r'(?<![:\w])/api/[^\s"\'<>]+', _stash, s)
    # redact absolute paths (windows and unix)
    s = re.sub(r'[A-Za-z]:\\[^\s"\'<>]+', '<abs-path>', s)
    s = re.sub(r'(?<![:\w])/(?:[^\s"\'<>]+/)+[^\s"\'<>]+', '<abs-path>', s)
    # redact tokens/long hex (before restoring protected routes, so routes are untouched)
    s = re.sub(r'Bearer\s+[^\s]+', 'Bearer <redacted>', s, flags=re.IGNORECASE)
    s = re.sub(r'\b[a-fA-F0-9]{32,}\b', '<redacted>', s)
    s = re.sub(r'sk-[A-Za-z0-9]{20,}', '<redacted>', s)
    # restore protected route templates
    for index, route in enumerate(routes):
        s = s.replace("\x00route%d\x00" % index, route)
    return s


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key).lower()
    if lowered in SENSITIVE_KEYS:
        return True
    parts = [part for part in re.split(r"[^a-z0-9]+", lowered) if part]
    return any(part in SENSITIVE_KEYS for part in parts)


def _is_fingerprint_key(key: Any) -> bool:
    """Keys holding integrity fingerprints (SHA-256 hashes, git commit ids, ...)."""
    lowered = str(key).lower()
    if lowered in FINGERPRINT_KEYS:
        return True
    parts = [part for part in re.split(r"[^a-z0-9]+", lowered) if part]
    return any(part in FINGERPRINT_KEYS for part in parts)


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_sensitive_key(k):
                out[k] = '<redacted>'
            elif _is_fingerprint_key(k):
                # preserve fingerprint fields (no token/path redaction applied to the value)
                out[k] = v
            else:
                out[k] = redact_obj(v)
        return out
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    return obj
