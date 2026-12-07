"""Checks against PyPrivacyCore declarations and PyDSR requests."""

import json
import sys

import pytest

pytest.importorskip("pyprivacycore")
pytest.importorskip("yaml")

from statguardian import privacy  # noqa: E402

DECLARATIONS = """
processing_activities:
  - id: crm_records
    repository: Squid-CRM
    purposes: [customer_service]
    data_categories: [direct_identifier, contact]
    data_subject_categories: [customers]
    legal_basis: {type: contract}
    retention: {policy: crm}
  - id: event_collection
    repository: PyTagShield
    purposes: [analytics]
    data_categories: [online_identifier, behavioural]
    data_subject_categories: [website_visitors]
    legal_basis: {type: consent}
    retention: {policy: events}
  - id: activation
    repository: PyReverseETL
    purposes: [advertising]
    data_categories: [online_identifier]
    data_subject_categories: [customers]
    legal_basis: {type: consent}
    retention: {policy: dlq}
"""


@pytest.fixture
def declarations(tmp_path):
    path = tmp_path / "processing.yaml"
    path.write_text(DECLARATIONS)
    return [str(path)]


def test_undeclared_and_special_category_columns(declarations):
    report = privacy.check_columns(["email", "phone", "health_notes", "page_views"], declarations, "crm_records")
    rules = {(f.rule, f.subject) for f in report.findings}
    assert ("privacy.special_category_undeclared", "health_notes") in rules
    assert ("privacy.category_undeclared", "page_views") in rules
    assert not report.passed
    assert privacy.check_columns(["email", "phone", "created_at"], declarations, "crm_records").passed


def test_unknown_activity(declarations):
    with pytest.raises(ValueError, match="crm_records"):
        privacy.check_columns(["email"], declarations, "nope")


def test_dsr_coverage_connectors_and_registry_only(declarations):
    report = privacy.check_dsr_coverage(declarations, connectors={"Squid-CRM": {}}, subject_category="customers")
    assert report.details["declared_systems"] == ["PyReverseETL", "Squid-CRM"]
    assert [f.subject for f in report.findings] == ["PyReverseETL"]
    ok = privacy.check_dsr_coverage(
        declarations, connectors={"Squid-CRM": {}}, registry_only=["PyReverseETL"], subject_category="customers"
    )
    assert ok.passed


def test_dsr_coverage_requests(declarations, tmp_path):
    pydsr = pytest.importorskip("pydsr")
    from datetime import datetime, timezone

    store = pydsr.RequestStore(str(tmp_path / "dsr.db"))
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    full = pydsr.DataSubjectRequest("erasure", "s1", now, ["Squid-CRM", "PyTagShield"])
    partial = pydsr.DataSubjectRequest("access", "s2", now, ["PyTagShield"])
    store.save(full)
    store.save(partial)
    report = privacy.check_dsr_coverage(
        declarations, store=str(tmp_path / "dsr.db"), registry_only=["PyReverseETL"]
    )
    assert report.details["requests_checked"] == 2
    assert [f.subject for f in report.findings] == [partial.request_id]
    assert "Squid-CRM" in report.findings[0].message


def test_cli_exit_codes(declarations, tmp_path, monkeypatch, capsys):
    from statguardian._cli import main

    data = tmp_path / "people.csv"
    data.write_text("email,diagnosis\na@example.com,x\n")
    monkeypatch.setattr(
        sys, "argv",
        ["statguardian", "privacy", "columns", "--declarations", declarations[0], "--activity", "crm_records", "--data", str(data)],
    )
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["findings"][0]["subject"] == "diagnosis"
