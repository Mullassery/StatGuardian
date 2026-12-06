"""HTTP service tests (fastapi-gated; no Rust extension needed)."""

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

_SERVER = Path(__file__).resolve().parents[1] / "python" / "statguardian" / "server.py"
_spec = importlib.util.spec_from_file_location("statguardian_server_under_test", _SERVER)
assert _spec and _spec.loader
_server = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _server
_spec.loader.exec_module(_server)


class _Report:
    def __init__(self, passed):
        self.passed = passed
        self.violation_count = 0 if passed else 1

    def summary(self):
        return "ok" if self.passed else "amount < 0"


def _app(passed=True):
    return _server.create_app(contract=object(), execute_fn=lambda _c, _df: _Report(passed))


def test_healthz_and_validate_passing():
    client = TestClient(_app(True))
    assert client.get("/healthz").json()["status"] == "ok"
    response = client.post(
        "/validate",
        json={"entity": {"attributes": {"amount": 10}}, "contract_id": "default"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["passed"] is True
    assert body["quality_score"] == 1.0


def test_validate_failure_reports_issue():
    client = TestClient(_app(False))
    response = client.post(
        "/validate",
        json={"entity": {"attributes": {"amount": -1}}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["passed"] is False
    assert "amount < 0" in body["issues"][0]


def test_unbound_contract_is_503():
    client = TestClient(_server.create_app(execute_fn=lambda _c, _df: _Report(True)))
    assert client.post("/validate", json={"entity": {"attributes": {}}}).status_code == 503


def test_detect_changes_reports_real_schema_drift():
    client = TestClient(_app(True))
    response = client.post(
        "/detect-changes",
        json={
            "current": {"id": "Int64", "email": "String", "score": "Float64"},
            "reference": {"id": "Int64", "email": "String", "legacy": "String"},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["breaking"] is True
    changes = {(c["change_type"], c["column"]) for c in body["changes"]}
    assert ("added", "score") in changes
    assert ("removed", "legacy") in changes
    assert "Column removed" in body["report"]


def test_detect_changes_identical_schemas_are_not_breaking():
    client = TestClient(_app(True))
    response = client.post(
        "/detect-changes",
        json={"current": {"id": "Int64"}, "reference": {"id": "Int64"}},
    )
    assert response.status_code == 200
    assert response.json() == {
        "changes": [],
        "breaking": False,
        "report": "Schema unchanged.",
    }


def test_detect_changes_rejects_invalid_severity():
    client = TestClient(_app(True))
    response = client.post(
        "/detect-changes",
        json={
            "current": {"id": "Int64"},
            "reference": {},
            "removed_severity": "fatal",
        },
    )
    assert response.status_code == 400


def test_validate_uses_pandas_dataframe():
    """The HTTP gate builds a one-row pandas frame.

    pandas is declared in the `api` extra so a clean
    ``pip install "statguardian[api]"`` provides it.
    """
    import pandas as pd

    seen = {}

    def execute_fn(_contract, frame):
        seen["type"] = type(frame)
        return _Report(True)

    client = TestClient(_server.create_app(contract=object(), execute_fn=execute_fn))
    response = client.post("/validate", json={"entity": {"attributes": {"amount": 10}}})
    assert response.status_code == 200, response.text
    assert seen["type"] is pd.DataFrame


class _ReportWithViolations:
    """Shape of the real engine report: passed is False only on blocking."""

    passed = True
    health_score = 0.9

    def __init__(self, severity):
        self.violations = [
            {"column": "segment", "check": "enum", "message": "1 value(s) not in allowed set", "severity": severity},
            {"column": "segment", "check": "enum_check", "message": "1 value(s) not in allowed set", "severity": severity},
        ]

    def summary(self):
        return "PASS"


def _violations_app(severity):
    return _server.create_app(
        contract=object(), execute_fn=lambda _c, _df: _ReportWithViolations(severity)
    )


def test_strict_gate_fails_on_error_severity_violation():
    """An out-of-contract enum value must not pass the default (strict) gate."""
    body = TestClient(_violations_app("Error")).post(
        "/validate", json={"entity": {"attributes": {"segment": "Bogus"}}}
    ).json()
    assert body["passed"] is False
    assert body["issues"] == ["error: segment: 1 value(s) not in allowed set"]
    assert body["quality_score"] == 0.9


def test_non_strict_gate_passes_errors_but_still_reports_them():
    body = TestClient(_violations_app("Error")).post(
        "/validate", json={"entity": {"attributes": {"segment": "Bogus"}}, "strict": False}
    ).json()
    assert body["passed"] is True
    assert body["issues"] == ["error: segment: 1 value(s) not in allowed set"]


def test_warnings_never_fail_but_are_reported():
    body = TestClient(_violations_app("Warning")).post(
        "/validate", json={"entity": {"attributes": {"segment": "Bogus"}}}
    ).json()
    assert body["passed"] is True
    assert body["issues"] == ["warning: segment: 1 value(s) not in allowed set"]
