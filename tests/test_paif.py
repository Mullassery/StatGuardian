"""PAIF output and pipeline checks (late data, SCD2, consent, unify)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import jsonschema
import polars as pl
import pytest

from statguardian.paif import PaifDocument, fingerprint, parse_duration, scope_from
from statguardian.pipeline_checks import (
    consent_coverage,
    scd2_integrity,
    time_profile,
    unify,
)

SCHEMA = json.loads((Path(__file__).parent / "paif-1.0.schema.json").read_text())
CLI = [sys.executable, "-m", "statguardian._cli"]


def run_cli(
    *args: str, env: dict | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **(env or {})}
    code = "import sys; from statguardian._cli import main; sys.argv=['statguardian', *sys.argv[1:]]; main()"
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=cwd,
    )


# -- emitter -------------------------------------------------------------------


def test_document_is_schema_valid_and_continues_traceparent():
    env = {"TRACEPARENT": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}
    doc = PaifDocument(
        "StatGuardian",
        "1.0",
        scope=scope_from(
            window="2026-12-13T00:00:00Z/2026-12-14T00:00:00Z", environ={}
        ),
        environ=env,
    )
    doc.add(
        "SG.X.Y", "high", "data_quality", "dataset:orders", "bad", evidence={"n": 1}
    )
    doc.check("datatypes", "dataset:orders", True)
    doc.count("dataset:orders", 10)
    doc.fresh("dataset:orders", "2026-12-13T23:00:00Z", sla_seconds=3600)
    out = doc.to_dict()
    jsonschema.validate(out, SCHEMA)
    assert out["trace"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert out["trace"]["parent_span_id"] == "00f067aa0ba902b7"
    assert out["correlation_id"] == out["trace"]["trace_id"]
    assert out["scope"]["mode"] == "incremental"


def test_scope_reads_workflow_environment_when_flags_absent():
    env = {
        "PAIF_WINDOW_START": "2026-12-13T00:00:00Z",
        "PAIF_WINDOW_END": "2026-12-14T00:00:00Z",
        "PAIF_WATERMARK": "2026-12-13T23:00:00Z",
        "PAIF_ALLOWED_LATENESS": "15m",
    }
    scope = scope_from(environ=env)
    assert scope["window"]["end"] == "2026-12-14T00:00:00Z"
    assert scope["allowed_lateness_seconds"] == 900
    with pytest.raises(ValueError):
        scope_from(window="2026-12-14T00:00:00Z/2026-12-13T00:00:00Z", environ={})
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_fingerprint_matches_the_family_definition():
    # Same algorithm as PyTaskWireCheck's reference reader.
    import hashlib

    expected = (
        "sha256:"
        + hashlib.sha256("\x1f".join(["T", "R", "dataset:x", "c"]).encode()).hexdigest()
    )
    assert fingerprint("T", "R", "dataset:x", "c") == expected


# -- late data & freshness -----------------------------------------------------------


def test_time_profile_counts_late_behind_watermark_and_outside_window():
    df = pl.DataFrame(
        {
            "event_time": [
                "2026-12-13T22:00:00Z",
                "2026-12-13T23:50:00Z",
                "2026-12-12T10:00:00Z",
                None,
            ],
            "ingest_time": [
                "2026-12-13T22:01:00Z",
                "2026-12-13T23:51:00Z",
                "2026-12-13T23:59:00Z",
                "2026-12-13T23:59:00Z",
            ],
        }
    )
    profile = time_profile(
        df,
        "event_time",
        ingest_column="ingest_time",
        watermark="2026-12-13T23:30:00Z",
        allowed_lateness_seconds=3600,
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z",
    )
    assert profile["late"] == 1  # the 2026-12-12 row arrived >1h after its event
    # cutoff = watermark - lateness = 22:30; the 22:00 and 2026-12-12 events are behind it
    assert profile["behind_watermark"] == 2
    assert profile["outside_window"] == 1
    assert profile["null_event_time"] == 1
    assert profile["max_event_time"] == "2026-12-13T23:50:00Z"


# -- SCD2 --------------------------------------------------------------------


def test_scd2_detects_overlaps_multiple_current_and_inversions():
    df = pl.DataFrame(
        {
            "customer_id": [1, 1, 2, 2, 3],
            "valid_from": [
                "2026-01-01",
                "2026-02-01",
                "2026-01-01",
                "2026-01-15",
                "2026-03-01",
            ],
            "valid_to": ["2026-03-01", None, None, None, "2026-02-01"],
        }
    )
    result = scd2_integrity(df, ["customer_id"], "valid_from", "valid_to")
    assert (
        result["overlapping_versions"] == 2
    )  # key 1 overlaps; key 2 has an open row then another
    assert result["keys_with_multiple_current"] == 1  # key 2
    assert result["inverted_ranges"] == 1  # key 3
    assert result["keys_without_current"] == 1  # key 3 closed


def test_scd2_clean_table():
    df = pl.DataFrame(
        {
            "k": [1, 1],
            "valid_from": ["2026-01-01", "2026-02-01"],
            "valid_to": ["2026-02-01", None],
        }
    )
    result = scd2_integrity(df, ["k"], "valid_from", "valid_to")
    assert all(
        result[k] == 0
        for k in (
            "overlapping_versions",
            "gaps",
            "inverted_ranges",
            "keys_with_multiple_current",
        )
    )


# -- consent -----------------------------------------------------------------------


def _record(subject: str, analytics: str, revision: int = 1) -> dict:
    return {
        "schema": "consent.v1",
        "consent_id": "cns_" + subject,
        "subject_id": subject,
        "source": "cmp",
        "policy_version": "2026.1",
        "consent_revision": revision,
        "jurisdiction": "IN",
        "status": "active",
        "purposes": {
            "essential": "granted",
            "analytics": analytics,
            "advertising": "denied",
        },
        "vendors": {},
        "collected_at": "2026-12-01T00:00:00Z",
        "effective_at": "2026-12-01T00:00:00Z",
        "proof_reference": "r",
        "collection_context": "web",
    }


def test_consent_uses_latest_revision_and_hashes_subjects():
    pytest.importorskip("pyconsent")
    df = pl.DataFrame({"subject_id": ["a", "a", "b", "c"]})
    records = [
        _record("a", "granted"),
        _record("b", "granted", 1),
        _record("b", "denied", 2),
    ]
    result = consent_coverage(df, "subject_id", "analytics", records)
    assert result["rows_without_consent"] == 2  # b withdrew; c has no record
    assert result["subjects_without_consent"] == 2
    assert all(ref.startswith("hmac-sha256:") for ref in result["subject_refs"])
    assert not {"a", "b", "c"} & set(result["subject_refs"])


# -- unify ---------------------------------------------------------------------------


def _frames():
    batch = pl.DataFrame(
        {
            "id": [1, 2, 3],
            "amount": [10.0, 20.0, 30.0],
            "updated_at": [
                "2026-12-13T10:00:00Z",
                "2026-12-13T10:00:00Z",
                "2026-12-13T10:00:00Z",
            ],
        }
    )
    stream = pl.DataFrame(
        {
            "id": [2, 4, 1, 5],
            "amount": [25.0, 40.0, 11.0, 50.0],
            "updated_at": [
                "2026-12-13T12:00:00Z",  # newer version of 2
                "2026-12-13T12:30:00Z",  # new key
                "2026-12-13T09:00:00Z",  # late and older for key 1 (batch has it)
                "2026-12-13T08:00:00Z",  # late, batch has no key 5: recovered
            ],
        }
    )
    return batch, stream


def test_unify_merges_dedups_drops_late_and_reconciles():
    batch, stream = _frames()
    result = unify(
        batch,
        stream,
        ["id"],
        "updated_at",
        watermark="2026-12-13T11:00:00Z",
        allowed_lateness_seconds=0,
    )
    frame = result["frame"]
    assert result["merged"] and result["reconciles"]
    assert frame.get_column("id").to_list() == [1, 2, 3, 4, 5]
    assert (
        frame.filter(pl.col("id") == 2).get_column("amount").item() == 25.0
    )  # newer stream wins
    assert (
        frame.filter(pl.col("id") == 1).get_column("amount").item() == 10.0
    )  # late row dropped
    assert result["dropped_late"] == 1 and result["late_recovered"] == 1
    assert result["superseded"] == 1
    assert (
        result["batch_rows"] + result["stream_rows"] - 1 - 1
        == result["output_rows"]
        == 5
    )


def test_unify_refuses_type_mismatch_and_handles_deletions():
    batch, stream = _frames()
    bad = stream.with_columns(pl.col("amount").cast(pl.String))
    result = unify(batch, bad, ["id"], "updated_at")
    assert not result["merged"] and result["type_mismatches"][0]["column"] == "amount"

    deletions = stream.with_columns(pl.Series("deleted", [False, False, False, True]))
    result = unify(
        batch.with_columns(pl.lit(False).alias("deleted")),
        deletions,
        ["id"],
        "updated_at",
        deleted_column="deleted",
    )
    assert 5 not in result["frame"].get_column("id").to_list()
    assert result["deleted"] == 1 and result["reconciles"]


# -- CLI end to end -------------------------------------------------------------------------


CONTRACT = """dataset stg_payments {
    schema {
        payment_id: int, not_null, unique
        amount:     float, min=0.0
    }
    quality {
        @blocking: uniqueness(payment_id) == 1.0
    }
}
"""


def test_validate_paif_cli_with_pipeline_checks(tmp_path):
    (tmp_path / "c.sg").write_text(CONTRACT)
    (tmp_path / "d.csv").write_text(
        "payment_id,amount,email,event_time\n"
        "1,5.0,a@example.com,2026-12-13T10:00:00Z\n"
        "2,-1.0,b@example.com,2026-12-13T11:00:00Z\n"
        "2,3.0,c@example.com,2026-12-13T12:00:00Z\n"
    )
    out = tmp_path / "out.paif.json"
    proc = run_cli(
        "validate",
        "--contract",
        str(tmp_path / "c.sg"),
        "--file",
        str(tmp_path / "d.csv"),
        "--format",
        "paif",
        "--output",
        str(out),
        "--event-time-column",
        "event_time",
        "--freshness-sla",
        "1h",
        "--expect-rows",
        "4",
        "--pii-scan",
        env={"TRACEPARENT": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
    )
    assert proc.returncode == 1, proc.stderr
    doc = json.loads(out.read_text())
    jsonschema.validate(doc, SCHEMA)
    rules = {f["rule_id"]: f for f in doc["findings"]}
    assert (
        rules["SG.UNIQUE.UNIQUENESS"]["severity"] == "critical"
    )  # blocking survives dedupe
    assert "SG.COUNT.MISMATCH" in rules
    assert rules["SG.PII.DETECTED"]["privacy"]["personal_data"] is True
    assert "a@example.com" not in out.read_text()
    assert doc["freshness"][0]["last_updated"] == "2026-12-13T12:00:00Z"
    assert doc["trace"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert doc["provenance"]["inputs"][0]["sha256"]
    # unpartitioned: the dataset is the scope, so validating another file
    # does not replace these findings in the family inbox
    assert doc["scope"]["key"] == "dataset:d"


def test_unify_cli_writes_dataset_and_paif(tmp_path):
    batch, stream = _frames()
    batch.write_csv(tmp_path / "orders_batch.csv")
    stream.write_ndjson(tmp_path / "orders_stream.ndjson")
    out = tmp_path / "u.paif.json"
    proc = run_cli(
        "unify",
        "--batch",
        str(tmp_path / "orders_batch.csv"),
        "--stream",
        str(tmp_path / "orders_stream.ndjson"),
        "--key",
        "id",
        "--event-time-column",
        "updated_at",
        "--unified-output",
        str(tmp_path / "orders.parquet"),
        "--output",
        str(out),
        "--fail-on",
        "critical",
        env={"PAIF_WATERMARK": "2026-12-13T11:00:00Z"},
    )
    assert proc.returncode == 0, proc.stderr
    doc = json.loads(out.read_text())
    jsonschema.validate(doc, SCHEMA)
    assert pl.read_parquet(tmp_path / "orders.parquet").height == 5
    counts = {(c["resource"], c["stage"]): c["count"] for c in doc["counts"]}
    assert counts[("dataset:orders", "output")] == 5
    assert counts[("dataset:orders", "dropped_late")] == 1
    assert {"kind": "counts", "resource": "dataset:orders", "passed": True} in doc[
        "checks"
    ]


def test_scd2_cli_json_and_exit_code(tmp_path):
    pl.DataFrame(
        {
            "k": [1, 1],
            "valid_from": ["2026-01-01", "2026-01-15"],
            "valid_to": [None, None],
        }
    ).write_csv(tmp_path / "dim.csv")
    proc = run_cli(
        "scd2",
        "--file",
        str(tmp_path / "dim.csv"),
        "--key",
        "k",
        "--valid-from",
        "valid_from",
        "--valid-to",
        "valid_to",
        "--format",
        "json",
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["keys_with_multiple_current"] == 1


def test_bad_input_is_exit_2(tmp_path):
    proc = run_cli(
        "scd2",
        "--file",
        str(tmp_path / "missing.csv"),
        "--key",
        "k",
        "--valid-from",
        "a",
        "--valid-to",
        "b",
    )
    assert proc.returncode == 2


def test_paif_output_dir_receives_a_copy(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAIF_OUTPUT_DIR", str(tmp_path / "inbox"))
    doc = PaifDocument("StatGuardian", "1.0", environ={})
    doc.add("SG.X", "low", "data_quality", "dataset:a", "m")
    doc.write(None)
    files = list((tmp_path / "inbox").glob("statguardian-*.paif.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text()) == json.loads(capsys.readouterr().out)


def test_write_to_dev_null_and_clear_error(tmp_path):
    doc = PaifDocument("StatGuardian", "1.0", environ={})
    doc.write("/dev/null")  # special files are written directly
    blocked = tmp_path / "file"
    blocked.write_text("x")
    with pytest.raises(OSError, match="could not write the PAIF report to"):
        doc.write(str(blocked / "out.json"))  # parent is a file
