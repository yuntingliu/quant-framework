"""Recover pinned inputs from a saved backtest before scheduling a new run."""

import hashlib
import json
from datetime import date

from alphalab.dataio import DataLoadError
from alphalab.strategy.source import inspect_strategy_source


def check_source(source, expected_hash, label):
    if not isinstance(source, str) or hashlib.sha256(source.encode()).hexdigest() != expected_hash:
        raise DataLoadError(f"The saved {label} source does not match its checksum")


def strategy_manifest(package):
    parameters = package.get("parameters") or {}
    return [
        {**entry, "parameters": dict(parameters.get(str(entry.get("id"))) or {})}
        for entry in package["manifest"]
    ]


def _manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def frozen_request(record, snapshots):
    try:
        provenance = json.loads(record["provenance_json"])
        settings = json.loads(record["settings_json"])
        if not isinstance(settings, dict) or not settings:
            raise DataLoadError("Execution settings were not retained for this backtest")
        data = provenance["data"]
        if provenance["profile"] != "runtime" or data["kind"] != "data_snapshot":
            raise DataLoadError("Replay requires a backtest saved with a runtime data snapshot")
        identity = provenance["data_manifest_id"]
        if snapshots.manifest(identity) != data["manifest"]:
            raise DataLoadError("The recorded manifest differs from the stored snapshot")
        project = record["strategy_project_id"]
        strategy = record["project_strategy_id"]
        if not project or not strategy or provenance["project_strategy"]["id"] != strategy:
            raise DataLoadError("Inconsistent strategy identity in the saved backtest")
        subject = project if strategy == "main" else f"{project}/{strategy}"
        if provenance["strategy_source_package"]["project_id"] != project or record["strategy_id"] != subject:
            raise DataLoadError("Inconsistent project identity in the saved backtest")
        if date.fromisoformat(record["start_date"]) >= date.fromisoformat(record["end_date"]):
            raise ValueError
        manifest = json.loads(record["strategy_manifest_json"])
        if not isinstance(manifest, list) or not manifest:
            raise DataLoadError("The saved strategy manifest is missing")
        pins = {"manifest_sha256": _manifest_digest(manifest)}
        for kind in ("strategy", "validation"):
            revision = record[f"{kind}_revision"]
            digest = record[f"{kind}_source_sha256"]
            package = provenance[f"{kind}_source_package"]
            if (type(revision) is not int or revision < 1
                    or revision != package["revision"] or digest != package["source_sha256"]):
                raise DataLoadError(f"Inconsistent {kind} revision or checksum in the saved backtest")
            check_source(record[f"{kind}_source"], digest, kind)
            pins[kind] = digest
        recipe = provenance["recipe_version"]
        if recipe is not None:
            check_source(recipe["source"], recipe["source_sha256"], "recipe")
        return {
            "replay_of": record["id"], "project_id": project, "strategy_id": strategy,
            "strategy_name": record["strategy_name"], "start_date": record["start_date"],
            "end_date": record["end_date"], "profile": "runtime", "revision": record["strategy_revision"],
            "validation_revision": record["validation_revision"], "settings": settings,
            "data_manifest_id": identity, "recipe_version": recipe,
            "replay_pins": {**pins, "code": provenance["code"]["source_sha256"], "environment": provenance["environment"]},
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise DataLoadError("Frozen replay inputs are missing or inconsistent in the saved backtest") from exc


def verify_packages(strategy, validation, pins):
    for label, package in (("strategy", strategy), ("validation", validation)):
        if not package or package["source_sha256"] != pins[label]:
            raise DataLoadError(f"The retained {label} revision differs from the saved backtest")
        check_source(package["source"], pins[label], label)

    try:
        manifest = strategy_manifest(strategy)
        expected_requirements = inspect_strategy_source(strategy["source"]).data_requirements
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DataLoadError("Invalid retained strategy metadata") from exc
    if _manifest_digest(manifest) != pins["manifest_sha256"]:
        raise DataLoadError("The retained strategy manifest or parameters differ from the saved backtest")
    if strategy["data_requirements"] != expected_requirements:
        raise DataLoadError("The retained data requirements differ from the strategy source")
