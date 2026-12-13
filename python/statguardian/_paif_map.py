"""Turn StatGuardian results into PAIF findings, checks, counts and freshness.

Severity mapping (StatGuardian -> PAIF): blocking -> critical, error -> high,
warning -> medium, info -> low. Rule ids are ``SG.<AREA>.<CHECK>`` and stay
stable across releases; the fingerprint discriminator is the column, so a
finding keeps its identity while its counts change between runs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .paif import PaifDocument

SEVERITY = {"blocking": "critical", "error": "high", "warning": "medium", "info": "low"}

# StatGuardian check name -> (PAIF category, check kind it attests, rule area)
_CHECKS: dict[str, tuple] = {
    "type_check": ("data_quality", "datatypes", "SCHEMA"),
    "column_exists": ("schema_evolution", "datatypes", "SCHEMA"),
    "not_null": ("data_quality", "nullability", "NULLS"),
    "null_check": ("data_quality", "nullability", "NULLS"),
    "completeness": ("data_quality", "nullability", "NULLS"),
    "unique": ("data_quality", "uniqueness", "UNIQUE"),
    "uniqueness": ("data_quality", "uniqueness", "UNIQUE"),
    "duplicates": ("data_quality", "uniqueness", "UNIQUE"),
    "consent": ("consent", "consent", "CONSENT"),
}
_ATTESTED = ("datatypes", "nullability", "uniqueness")


def dataset_id(name: str) -> str:
    return f"dataset:{name}"


def add_validation(
    doc: PaifDocument, report: Mapping[str, Any], *, data_path: str | None = None
) -> str:
    """Map a ``validate``/``stream`` JSON report. Returns the dataset resource id."""
    rid = dataset_id(report.get("dataset") or "unknown")
    failed_kinds = set()
    for v in report.get("violations", []) or report.get("findings", []):
        check = str(v.get("check", "unknown"))
        category, kind, area = _CHECKS.get(check, ("data_quality", None, "QUALITY"))
        if check.startswith("drift") or "drift" in check:
            category, area = "data_drift", "DRIFT"
        if kind:
            failed_kinds.add(kind)
        column = v.get("column") or ""
        evidence: dict[str, Any] = {"check": check, "column": column}
        for key in ("observed", "expected"):
            if v.get(key) is not None:
                evidence[key] = v[key]
        rows = v.get("row_indices") or []
        if rows:
            evidence["rows_affected"] = len(rows)
            evidence["row_indices"] = rows[:20]  # indices, never values
        doc.add(
            f"SG.{area}.{check.upper()}",
            SEVERITY.get(str(v.get("severity", "error")), "high"),
            category,
            rid,
            str(v.get("message") or check),
            evidence=evidence,
            recommendation=_RECOMMEND.get(kind or area.lower()),
            discriminator=column,
            path=data_path,
        )
    for d in report.get("drift_results", []) or []:
        if d.get("passed", True):
            continue
        column = d.get("column", "")
        doc.add(
            "SG.DRIFT.{}".format(str(d.get("metric", "stat")).upper()),
            "medium",
            "data_drift",
            rid,
            "Drift on {}.{}: {} vs threshold {}".format(
                column, d.get("metric"), d.get("drift"), d.get("threshold")
            ),
            evidence={
                k: d.get(k)
                for k in ("column", "metric", "drift", "threshold")
                if k in d
            },
            recommendation="Compare against the reference data and confirm the shift is expected.",
            discriminator="{}.{}".format(column, d.get("metric")),
        )
    for kind in _ATTESTED:
        doc.check(kind, rid, kind not in failed_kinds)
    rows = report.get(
        "row_count", report.get("records_processed", report.get("records"))
    )
    if isinstance(rows, int):
        doc.count(rid, rows)
    health = report.get("health") or {}
    if health:
        doc.provenance.setdefault(
            "statguardian_health", {k: health.get(k) for k in ("score", "grade")}
        )
    return rid


_RECOMMEND = {
    "datatypes": "Fix the producer's types or add `coerce` to the contract if the cast is intended.",
    "nullability": "Find the stage that drops values; backfill or tighten the upstream contract.",
    "uniqueness": "Deduplicate on the key upstream; check retries or replays that double-load rows.",
    "quality": "Inspect the rows by index and the stage that produced them.",
    "consent": "Exclude rows without consent for this purpose before processing.",
}


def add_expected_rows(
    doc: PaifDocument, rid: str, actual: int | None, expected: int, tolerance: float
) -> None:
    if actual is None:
        return
    allowed = tolerance * max(expected, 1)
    if abs(actual - expected) > allowed:
        doc.add(
            "SG.COUNT.MISMATCH",
            "critical",
            "data_quality",
            rid,
            "Row count %d does not match the expected %d (tolerance %.1f%%)"
            % (actual, expected, tolerance * 100),
            evidence={"actual": actual, "expected": expected, "tolerance": tolerance},
            recommendation="Reconcile with the source: look for dropped, duplicated or partially loaded batches.",
        )
        doc.check("counts", rid, False)
    else:
        doc.check("counts", rid, True)


def add_time_profile(
    doc: PaifDocument,
    rid: str,
    profile: Mapping[str, Any],
    *,
    sla_seconds: int | None,
    max_late_fraction: float = 0.0,
) -> None:
    rows = max(int(profile.get("rows") or 0), 1)
    if profile.get("max_event_time"):
        doc.fresh(rid, profile["max_event_time"], sla_seconds=sla_seconds)
    late = profile.get("late")
    if late is not None:
        doc.count(rid, int(late), "late")
        if late / rows > max_late_fraction:
            doc.add(
                "SG.LATE.EVENTS",
                "medium",
                "late_data",
                rid,
                "%d of %d events arrived later than the allowed lateness"
                % (late, rows),
                evidence={
                    k: profile.get(k) for k in ("late", "rows", "max_delay_seconds")
                },
                recommendation="Raise allowed lateness, or reprocess the affected windows.",
            )
    behind = profile.get("behind_watermark")
    if behind:
        doc.count(rid, int(behind), "dropped_late")
        doc.add(
            "SG.LATE.BEHIND_WATERMARK",
            "high",
            "late_data",
            rid,
            "%d events are older than watermark minus allowed lateness; a streaming job would drop them"
            % behind,
            evidence={
                k: profile.get(k) for k in ("behind_watermark", "watermark", "rows")
            },
            recommendation="Route them to a late-data path or reprocess the closed windows in batch.",
        )
    lag = profile.get("watermark_lag_seconds")
    if lag is not None and sla_seconds is not None and lag > sla_seconds:
        doc.add(
            "SG.WATERMARK.STALE",
            "medium",
            "freshness",
            rid,
            "Newest event is %ds behind the watermark (SLA %ds)" % (lag, sla_seconds),
            evidence={"watermark_lag_seconds": lag, "sla_seconds": sla_seconds},
            recommendation="Check the producer and the source partitions that stopped advancing.",
        )
    outside = profile.get("outside_window")
    if outside:
        doc.add(
            "SG.LATE.OUTSIDE_WINDOW",
            "medium",
            "late_data",
            rid,
            "%d rows fall outside the run's window (late arrivals for earlier windows)"
            % outside,
            evidence={"outside_window": outside},
            recommendation="Reprocess the earlier windows those rows belong to.",
        )
    if profile.get("null_event_time"):
        doc.add(
            "SG.LATE.NULL_EVENT_TIME",
            "high",
            "data_quality",
            rid,
            "%d rows have no event time and cannot be windowed"
            % profile["null_event_time"],
            evidence={"null_event_time": profile["null_event_time"]},
        )
    doc.check("late_data", rid, not (profile.get("behind_watermark") or 0))


def add_pii(
    doc: PaifDocument, rid: str, findings: Sequence[Any], declared: Sequence[str] = ()
) -> None:
    by_type: dict[str, dict[str, Any]] = {}
    for f in findings:
        entry = by_type.setdefault(f.pii_type, {"columns": [], "risk": f.risk})
        entry["columns"].append(f.column)
    undeclared = [
        c for e in by_type.values() for c in e["columns"] if c not in declared
    ]
    for pii_type, entry in sorted(by_type.items()):
        cols = sorted(set(entry["columns"]))
        if all(c in declared for c in cols):
            continue
        doc.add(
            "SG.PII.DETECTED",
            {"high": "high", "medium": "medium"}.get(entry["risk"], "low"),
            "privacy",
            rid,
            "Columns look like {} personal data: {}".format(pii_type, ", ".join(cols)),
            evidence={"pii_type": pii_type, "columns": cols},
            recommendation="Declare the columns in privacy/processing.yaml, or mask/drop them before this stage.",
            privacy={"personal_data": True, "categories": [pii_type]},
            discriminator=pii_type,
        )
    doc.check("pii", rid, not undeclared)


def add_privacy_report(
    doc: PaifDocument, report: Mapping[str, Any], *, kind: str, rid: str
) -> None:
    for f in report.get("findings", []):
        rule = str(f.get("rule", "finding"))
        category = "dsr" if kind == "dsr-coverage" else "privacy"
        doc.add(
            "SG.PRIVACY.{}".format(rule.upper().replace("-", "_")),
            "high",
            category,
            rid,
            str(f.get("message")),
            evidence={"subject": f.get("subject"), "rule": rule},
            recommendation=(
                "Add a PyDSR connector or registry check for this system."
                if category == "dsr"
                else "Declare the category for the activity, or stop sending the column to it."
            ),
            privacy={"personal_data": True, "categories": []}
            if category == "privacy"
            else None,
            discriminator="{}:{}".format(rule, f.get("subject")),
        )


def add_scd2(doc: PaifDocument, rid: str, result: Mapping[str, Any]) -> None:
    problems = {
        "inverted_ranges": ("critical", "valid_from is not before valid_to"),
        "overlapping_versions": ("critical", "versions of one key overlap in time"),
        "keys_with_multiple_current": (
            "critical",
            "keys have more than one current version",
        ),
        "keys_without_current": (
            "medium",
            "keys have no current version (deleted or broken close-out)",
        ),
        "gaps": ("low", "gaps between consecutive versions"),
        "current_flag_mismatch": (
            "high",
            "current flag disagrees with an open valid_to",
        ),
    }
    failed = False
    for key, (severity, text) in problems.items():
        n = int(result.get(key) or 0)
        if not n:
            continue
        failed = failed or severity in ("critical", "high")
        doc.add(
            f"SG.SCD2.{key.upper()}",
            severity,
            "scd_integrity",
            rid,
            "%d %s" % (n, text),
            evidence={key: n, "rows": result.get("rows"), "keys": result.get("keys")},
            recommendation="Fix the merge that closes the previous version before inserting the new one.",
        )
    doc.check("scd_integrity", rid, not failed)
    doc.count(rid, int(result.get("rows") or 0))


def add_consent(doc: PaifDocument, rid: str, result: Mapping[str, Any]) -> None:
    blocked = int(result.get("rows_without_consent") or 0)
    if blocked:
        doc.add(
            "SG.CONSENT.MISSING",
            "critical",
            "consent",
            rid,
            "%d rows (%d subjects) have no consent permitting purpose '%s'"
            % (
                blocked,
                result.get("subjects_without_consent", 0),
                result.get("purpose"),
            ),
            evidence={
                "purpose": result.get("purpose"),
                "destination": result.get("destination"),
                "outcomes": result.get("outcomes"),
                "subject_refs": result.get("subject_refs"),
            },
            recommendation="Filter these subjects out before processing for this purpose.",
            privacy={"personal_data": True, "categories": []},
            discriminator=str(result.get("purpose")),
        )
    doc.check("consent", rid, not blocked)
    doc.count(rid, int(result.get("rows") or 0), "input")
    if blocked:
        doc.count(rid, blocked, "rejected")


def add_unify(
    doc: PaifDocument,
    batch_rid: str,
    stream_rid: str,
    out_rid: str,
    result: Mapping[str, Any],
) -> None:
    related = [
        {"id": batch_rid, "relation": "upstream"},
        {"id": stream_rid, "relation": "upstream"},
    ]
    for m in result.get("type_mismatches", []):
        doc.add(
            "SG.UNIFY.TYPE_MISMATCH",
            "critical" if not result.get("merged") else "medium",
            "data_quality",
            out_rid,
            "Column {} is {} in batch but {} in stream".format(
                m["column"], m["batch"], m["stream"]
            ),
            evidence=dict(m),
            related=related,
            recommendation="Align the producer types before unifying; the merge was refused."
            if not result.get("merged")
            else None,
            discriminator=m["column"],
        )
    doc.check("datatypes", out_rid, bool(result.get("merged")))
    for side, cols in (
        ("batch", result.get("columns_only_in_batch")),
        ("stream", result.get("columns_only_in_stream")),
    ):
        if cols:
            doc.add(
                "SG.UNIFY.SCHEMA_DIVERGENCE",
                "medium",
                "schema_evolution",
                out_rid,
                "Columns only in {}: {} (filled with nulls on the other side)".format(
                    side, ", ".join(cols)
                ),
                evidence={"side": side, "columns": list(cols)},
                related=related,
                discriminator=side,
            )
    doc.count(batch_rid, int(result.get("batch_rows") or 0))
    doc.count(stream_rid, int(result.get("stream_rows") or 0))
    if not result.get("merged"):
        return
    doc.count(out_rid, int(result["output_rows"]))
    for stage, key in (
        ("dropped_late", "dropped_late"),
        ("deduplicated", "superseded"),
        ("deleted", "deleted"),
        ("late", "late_recovered"),
    ):
        doc.count(out_rid, int(result.get(key) or 0), stage)
    if not result.get("reconciles"):
        doc.add(
            "SG.UNIFY.COUNT_MISMATCH",
            "critical",
            "data_quality",
            out_rid,
            "Unified rows %d != batch + stream - dropped - superseded - deleted = %d"
            % (result["output_rows"], result["expected_output_rows"]),
            evidence={
                k: result.get(k)
                for k in (
                    "batch_rows",
                    "stream_rows",
                    "dropped_late",
                    "superseded",
                    "deleted",
                    "output_rows",
                    "expected_output_rows",
                )
            },
            related=related,
        )
    doc.check("counts", out_rid, bool(result.get("reconciles")))
    if result.get("dropped_late"):
        doc.add(
            "SG.UNIFY.DROPPED_LATE",
            "medium",
            "late_data",
            out_rid,
            "%d late stream rows were dropped because batch already covers their keys"
            % result["dropped_late"],
            evidence={"dropped_late": result["dropped_late"]},
            related=related,
        )
    if result.get("late_recovered"):
        doc.add(
            "SG.UNIFY.LATE_RECOVERED",
            "low",
            "late_data",
            out_rid,
            "%d late stream rows were kept because batch has no row for their keys"
            % result["late_recovered"],
            evidence={"late_recovered": result["late_recovered"]},
            related=related,
        )
    if result.get("conflicting_keys"):
        doc.add(
            "SG.UNIFY.CONFLICTS_RESOLVED",
            "info",
            "data_quality",
            out_rid,
            "%d keys had both batch and stream versions; resolved by version/event time and precedence"
            % result["conflicting_keys"],
            evidence={
                "conflicting_keys": result["conflicting_keys"],
                "keys_in_both": result.get("keys_in_both"),
            },
            related=related,
        )
    if result.get("max_event_time"):
        doc.fresh(out_rid, result["max_event_time"])
