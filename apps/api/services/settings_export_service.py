from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

from apps.api.services import model_provider_service as models
from apps.api.services import search_provider_service as search

EXPORT_VERSION = 1
_PROFILE_FIELDS = ("id", "name", "base_url", "model")


def export_settings() -> dict:
    model_settings = models.read_settings()
    search_settings = search.read_settings()
    return {
        "version": 1,
        "models": {
            "active_id": model_settings["active_id"],
            "profiles": [
                {k: v for k, v in profile.items() if k != "api_key"}
                | {"has_api_key": bool(profile.get("api_key"))}
                for profile in model_settings["profiles"]
            ],
        },
        "search": {
            **{k: v for k, v in search_settings.items() if k != "brave_api_key"},
            "has_brave_api_key": bool(search_settings.get("brave_api_key")),
        },
    }


def _is_loopback(url: str) -> bool:
    return urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}



def _clean_profile(profile: dict) -> dict:
    clean = {}

    for field in _PROFILE_FIELDS:
        value = profile.get(field)

        if not isinstance(value, str):
            raise ValueError(f"Profile field '{field}' must be a string.")

        clean[field] = value.strip()

    clean["base_url"] = clean["base_url"].rstrip("/")
    return clean



def _validate_bundle(bundle: dict) -> None:
    if not isinstance(bundle, dict) or bundle.get("version") != EXPORT_VERSION:
        raise ValueError("Unsupported settings export version.")
    model_part, search_part = bundle.get("models"), bundle.get("search")
    if not isinstance(model_part, dict) or not isinstance(model_part.get("profiles"), list):
        raise ValueError("Export has no model profiles.")
    if not isinstance(search_part, dict):
        raise ValueError("Export has no search settings.")
    if "brave_api_key" in search_part:
        raise ValueError("Export contains a raw key; refusing to import.")
    ids = set()
    for profile in model_part["profiles"]:
        if not isinstance(profile, dict):
            raise ValueError("Invalid profile entry.")
        if "api_key" in profile:
            raise ValueError("Export contains a raw key; refusing to import.")
        clean = _clean_profile(profile)
        if not all(clean[f] for f in _PROFILE_FIELDS):
            raise ValueError("Every profile needs an id, name, base URL and model.")
        if clean["id"] in ids:
            raise ValueError("Duplicate profile id in export.")
        ids.add(clean["id"])
        # Reuse the existing URL/model rules; the placeholder only satisfies the key check.
        models.validate_profile({**clean, "api_key": "placeholder"})
    if len(model_part["profiles"]) > 20:
        raise ValueError("At most 20 provider profiles are supported.")
    if len(ids) > 20:
        raise ValueError("At most 20 provider profiles are supported.")
    active = model_part.get("active_id")
    if active is not None and active not in ids:
        raise ValueError("Active profile is not part of the export.")
    if search_part.get("provider") not in {"openrouter", "brave", "off"}:
        raise ValueError("Unknown search provider.")


def _build_plan(bundle: dict) -> tuple[dict, dict]:
    _validate_bundle(bundle)
    current = models.read_settings()
    existing = {row["id"]: row for row in current["profiles"]}
    rows = dict(existing)
    report = {
    "added": [],
    "changed": [],
    "unchanged": [],
    "preserved": [],
    "needs_key": [],
    }
    imported_ids = {
    profile["id"] for profile in bundle["models"]["profiles"]
    }
    for raw in bundle["models"]["profiles"]:
        item = _clean_profile(raw)
        old = existing.get(item["id"])
        same_url = bool(old) and old["base_url"].rstrip("/") == item["base_url"]
        key = old.get("api_key", "") if same_url else ""  # never borrow another origin's key
        if old is None:
            status = "added"
        elif any(old.get(f) != item[f] for f in ("name", "base_url", "model")):
            status = "changed"
        else:
            status = "unchanged"
        report[status].append(item["id"])
        if not key and not _is_loopback(item["base_url"]):
            report["needs_key"].append(item["id"])
        rows[item["id"]] = {**item, "api_key": key}

    report["preserved"] = [
    profile_id
    for profile_id in existing
    if profile_id not in imported_ids
    ]
    active = current["active_id"]
    wanted = bundle["models"].get("active_id")
    if wanted and wanted not in report["needs_key"]:
        active = wanted
    if active in report["needs_key"]:
        active = None  # a profile without its key must not stay active
    report["active_id"] = active
    report["search_provider"] = bundle["search"]["provider"]
    return report, {"version": 1, "active_id": active, "profiles": list(rows.values())}


def preview_import(bundle: dict) -> dict:
    return _build_plan(bundle)[0]


def _write_private(path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream)
    os.replace(temporary, path)
    if os.name != "nt":
        path.chmod(0o600)


def apply_import(bundle: dict) -> dict:
    report, new_models = _build_plan(bundle)  # validates first; raises before any write
    paths = [models.settings_path(), search.settings_path()]
    snapshot = {p: (p.read_bytes() if p.exists() else None) for p in paths}
    try:
        with models._LOCK:
            _write_private(models.settings_path(), new_models)
        incoming = bundle["search"]
        try:
            search.save_settings(
                {
                    "provider": incoming["provider"],
                    "model_profile_id": incoming.get("model_profile_id"),
                    "brave_api_key": "",  # blank keeps this installation's own key
                }
            )
            report["search_applied"] = True
        except ValueError as error:  # e.g. the search key is missing here
            report["search_applied"] = False
            report["search_error"] = str(error)
    except Exception:
        for path, data in snapshot.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        raise
    return report
