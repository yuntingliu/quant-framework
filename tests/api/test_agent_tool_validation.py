"""The agent must be told what was wrong with a data-tool call."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.main import app


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"symbols": []}, "symbols"),
        ({"datasets": ["bogus"]}, "bogus"),
        ({"template_id": "nope"}, "nope"),
        ({"bar_chunk_days": 0}, "greater than or equal to 1"),
    ],
)
def test_invalid_input_returns_422_with_the_reason(value, message):
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/agent/data-tools/data.plan_sync/invoke", json={"input": value})

    assert response.status_code == 422
    assert message in str(response.json()["detail"])
