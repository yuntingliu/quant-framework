"""Static contract tests for the generic serial delegation protocol v1.0."""

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "integrations" / "conexus" / "delegation" / "protocol.v1.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)

DIGEST = "a" * 64
SECOND_DIGEST = "0123456789abcdef" * 4
NON_COMPLETED_STATUSES = ("blocked", "incomplete", "failed", "cancelled")
ALL_STATUSES = ("completed",) + NON_COMPLETED_STATUSES


def identity():
    return {
        "root_run_id": "run-root-1",
        "parent_task_id": "task-parent-1",
        "child_task_id": "task-child-1",
        "attempt_id": "attempt-1",
    }


def reference(ref_id="ref-1", digest=DIGEST):
    return {"id": ref_id, "sha256": digest}


def valid_request():
    return {
        "kind": "delegation_request",
        "version": "1.0",
        **identity(),
        "role": "readonly_statistician",
        "requirements": ["Count rows in the frozen sample."],
        "inputs": {"sample": {"rows": 3}},
        "source_refs": [reference("source-1")],
        "data_refs": [],
        "output_schema_id": "delegation.statistics.v1",
        "completion_criteria": ["Return the exact row count."],
        "permissions": {
            "tools": [],
            "write_scopes": [],
            "allow_execution": False,
        },
        "budget": {
            "timeout_ms": 1000,
            "max_tokens": 0,
            "max_cost_micros": 0,
        },
    }


def valid_result(status="completed"):
    payload = {
        "kind": "delegation_result",
        "version": "1.0",
        **identity(),
        "status": status,
        "evidence_refs": [reference("evidence-1")],
        "output_refs": [],
    }
    if status == "completed":
        payload["result"] = {"row_count": 3}
    else:
        payload["reason"] = "Stopped before completion."
    return payload


def assert_valid(payload):
    errors = sorted(VALIDATOR.iter_errors(payload), key=lambda error: list(error.absolute_path))
    assert not errors, [f"{list(error.absolute_path)}: {error.message}" for error in errors]


def assert_invalid(payload):
    assert list(VALIDATOR.iter_errors(payload)), f"Expected rejection: {payload!r}"


def test_schema_is_valid_draft_2020_12():
    Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert len(SCHEMA["oneOf"]) == 2
    assert "delegation_request" in SCHEMA["$defs"]
    assert "delegation_result" in SCHEMA["$defs"]


@pytest.mark.parametrize("ref_field", ("source_refs", "data_refs"))
def test_valid_request_with_single_non_empty_ref_list(ref_field):
    payload = valid_request()
    payload["source_refs"] = []
    payload["data_refs"] = []
    payload[ref_field] = [reference("ref-1", SECOND_DIGEST)]
    assert_valid(payload)


def test_valid_request_with_both_ref_lists_and_open_payloads():
    payload = valid_request()
    payload["data_refs"] = [reference("data-1", SECOND_DIGEST)]
    payload["inputs"] = {"nested": {"values": [1, 2, 3]}, "flag": True, "note": None}
    payload["permissions"] = {"tools": ["read"], "write_scopes": [], "allow_execution": True}
    payload["budget"] = {"timeout_ms": 1, "max_tokens": 100, "max_cost_micros": 500}
    assert_valid(payload)


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_valid_result_for_every_status(status):
    assert_valid(valid_result(status))


@pytest.mark.parametrize(
    "field",
    (
        "kind",
        "version",
        "root_run_id",
        "parent_task_id",
        "child_task_id",
        "attempt_id",
        "role",
        "requirements",
        "inputs",
        "source_refs",
        "data_refs",
        "output_schema_id",
        "completion_criteria",
        "permissions",
        "budget",
    ),
)
def test_request_missing_required_field(field):
    payload = valid_request()
    del payload[field]
    assert_invalid(payload)


@pytest.mark.parametrize(
    ("parent", "field"),
    (
        ("permissions", "tools"),
        ("permissions", "write_scopes"),
        ("permissions", "allow_execution"),
        ("budget", "timeout_ms"),
        ("budget", "max_tokens"),
        ("budget", "max_cost_micros"),
    ),
)
def test_request_missing_nested_required_field(parent, field):
    payload = valid_request()
    del payload[parent][field]
    assert_invalid(payload)


@pytest.mark.parametrize(
    "field",
    (
        "kind",
        "version",
        "root_run_id",
        "parent_task_id",
        "child_task_id",
        "attempt_id",
        "status",
        "evidence_refs",
        "output_refs",
    ),
)
def test_result_missing_required_field(field):
    payload = valid_result()
    del payload[field]
    assert_invalid(payload)


def test_completed_result_missing_result():
    payload = valid_result("completed")
    del payload["result"]
    assert_invalid(payload)


@pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
def test_non_completed_result_missing_reason(status):
    payload = valid_result(status)
    del payload["reason"]
    assert_invalid(payload)


@pytest.mark.parametrize("builder", (valid_request, valid_result))
@pytest.mark.parametrize("version", ("0.9", "1.0.0", "2.0", " 1.0 ", "", 1.0, 1, None, True))
def test_invalid_version(builder, version):
    payload = builder()
    payload["version"] = version
    assert_invalid(payload)


@pytest.mark.parametrize("kind", ("delegation_result", "request", "", None, 1))
def test_request_kind_mismatch(kind):
    payload = valid_request()
    payload["kind"] = kind
    assert_invalid(payload)


@pytest.mark.parametrize("kind", ("delegation_request", "result", "", None, 1))
def test_result_kind_mismatch(kind):
    payload = valid_result()
    payload["kind"] = kind
    assert_invalid(payload)


@pytest.mark.parametrize(
    "digest",
    (
        "A" * 64,
        "a" * 63,
        "a" * 65,
        "g" * 64,
        " " + "a" * 63,
        "",
        "a" * 62 + "  ",
        "a" * 64 + "\n",
        None,
        123,
    ),
)
@pytest.mark.parametrize("ref_field", ("source_refs", "data_refs"))
def test_request_invalid_sha256(ref_field, digest):
    payload = valid_request()
    payload["source_refs"] = []
    payload["data_refs"] = []
    payload[ref_field] = [reference("ref-1", digest)]
    assert_invalid(payload)


@pytest.mark.parametrize("digest", ("A" * 64, "a" * 63, "g" * 64, "", None))
@pytest.mark.parametrize("ref_field", ("evidence_refs", "output_refs"))
def test_result_invalid_sha256(ref_field, digest):
    payload = valid_result()
    payload[ref_field] = [reference("ref-1", digest)]
    assert_invalid(payload)


@pytest.mark.parametrize("ref_id", ("", "  \t\n ", None, 7))
def test_reference_id_must_be_non_blank(ref_id):
    payload = valid_request()
    payload["source_refs"] = [reference(ref_id)]
    assert_invalid(payload)


def test_reference_rejects_extra_property():
    payload = valid_request()
    payload["source_refs"] = [{"id": "source-1", "sha256": DIGEST, "locator": "row:1"}]
    assert_invalid(payload)


@pytest.mark.parametrize("tools", ("read", [1], ["read", ""], ["  "], None, 1))
def test_permission_tools_type_errors(tools):
    payload = valid_request()
    payload["permissions"]["tools"] = tools
    assert_invalid(payload)


@pytest.mark.parametrize("write_scopes", ("data/read", [None], [" "], 0))
def test_permission_write_scopes_type_errors(write_scopes):
    payload = valid_request()
    payload["permissions"]["write_scopes"] = write_scopes
    assert_invalid(payload)


@pytest.mark.parametrize("allow_execution", ("false", 0, None, [], {}))
def test_permission_allow_execution_type_errors(allow_execution):
    payload = valid_request()
    payload["permissions"]["allow_execution"] = allow_execution
    assert_invalid(payload)


def test_permissions_reject_unknown_property():
    payload = valid_request()
    payload["permissions"]["confirm"] = True
    assert_invalid(payload)


@pytest.mark.parametrize("value", (0, -1, 1.5, "1000", True, None))
def test_timeout_must_be_positive_integer(value):
    payload = valid_request()
    payload["budget"]["timeout_ms"] = value
    assert_invalid(payload)


@pytest.mark.parametrize("field", ("max_tokens", "max_cost_micros"))
@pytest.mark.parametrize("value", (-1, -100, 1.5, "0", False, None))
def test_non_negative_budget_fields(field, value):
    payload = valid_request()
    payload["budget"][field] = value
    assert_invalid(payload)


def test_budget_rejects_unknown_property():
    payload = valid_request()
    payload["budget"]["currency"] = "USD"
    assert_invalid(payload)


@pytest.mark.parametrize(
    "field",
    (
        "root_run_id",
        "parent_task_id",
        "child_task_id",
        "attempt_id",
        "role",
        "output_schema_id",
    ),
)
@pytest.mark.parametrize("value", ("", "   ", " \t\n "))
def test_request_blank_text_rejected(field, value):
    payload = valid_request()
    payload[field] = value
    assert_invalid(payload)


@pytest.mark.parametrize("field", ("root_run_id", "parent_task_id", "child_task_id", "attempt_id"))
@pytest.mark.parametrize("value", ("", "   ", " \t\n "))
def test_result_blank_id_rejected(field, value):
    payload = valid_result()
    payload[field] = value
    assert_invalid(payload)


@pytest.mark.parametrize("field", ("requirements", "completion_criteria"))
@pytest.mark.parametrize("value", ([], [""], ["ok", " \t "], ["ok", 3], "ok"))
def test_request_text_arrays(field, value):
    payload = valid_request()
    payload[field] = value
    assert_invalid(payload)


@pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
@pytest.mark.parametrize("reason", ("", "   ", " \t\n "))
def test_non_completed_blank_reason_rejected(status, reason):
    payload = valid_result(status)
    payload["reason"] = reason
    assert_invalid(payload)


def test_completed_status_forbids_reason():
    payload = valid_result("completed")
    payload["reason"] = "no failure"
    assert_invalid(payload)


@pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
def test_non_completed_status_forbids_result(status):
    payload = valid_result(status)
    payload["result"] = {"row_count": 3}
    assert_invalid(payload)


def test_completed_status_requires_non_empty_result_and_evidence():
    empty_result = valid_result("completed")
    empty_result["result"] = {}
    assert_invalid(empty_result)
    empty_evidence = valid_result("completed")
    empty_evidence["evidence_refs"] = []
    assert_invalid(empty_evidence)


@pytest.mark.parametrize("status", ("done", "accepted", "approved", "", None, 1))
def test_unknown_status_rejected(status):
    payload = valid_result()
    payload["status"] = status
    assert_invalid(payload)


@pytest.mark.parametrize("builder", (valid_request, valid_result))
@pytest.mark.parametrize(
    "extra",
    (
        "key",
        "authorization",
        "authorization_statement",
        "user_approved",
        "approved",
        "accepted",
        "acceptance_receipt",
        "financial_review_status",
        "reviewer_node_id",
        "candidate",
        "round",
        "parent_run_id",
        "depth",
    ),
)
def test_unknown_top_level_fields_rejected(builder, extra):
    payload = builder()
    payload[extra] = "value"
    assert_invalid(payload)


def test_request_with_result_fields_rejected():
    payload = valid_request()
    payload.update({"status": "completed", "evidence_refs": [], "output_refs": []})
    assert_invalid(payload)


def test_result_with_request_fields_rejected():
    payload = valid_result()
    payload.update(
        {
            "role": "readonly_statistician",
            "requirements": ["Count rows."],
            "permissions": {"tools": [], "write_scopes": [], "allow_execution": False},
            "budget": {"timeout_ms": 1000, "max_tokens": 0, "max_cost_micros": 0},
        }
    )
    assert_invalid(payload)


@pytest.mark.parametrize("kind", ("delegation_request", "delegation_result"))
def test_hybrid_payload_rejected(kind):
    payload = valid_request()
    payload["kind"] = kind
    payload["status"] = "completed"
    payload["result"] = {"row_count": 3}
    assert_invalid(payload)


def test_deepcopy_isolation_of_valid_payloads():
    request_payload = copy.deepcopy(valid_request())
    result_payload = copy.deepcopy(valid_result())
    assert_valid(request_payload)
    assert_valid(result_payload)
