"""CLI glue for PAIF output and the pipeline checks (scd2, consent, unify).

Exit codes for the commands added here, consistent with the family:
0 = no finding at or above ``--fail-on``; 1 = at least one; 2 = usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import __version__
from .paif import SEVERITIES, PaifDocument, otel_span, parse_duration, scope_from

TOOL = "StatGuardian"


def add_scope_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group(
        "PAIF / workflow (defaults come from PAIF_* environment variables)"
    )
    g.add_argument(
        "--output",
        metavar="PATH",
        help="write the PAIF document here (default: stdout)",
    )
    g.add_argument(
        "--mode",
        choices=["batch", "snapshot", "incremental", "streaming"],
        default=None,
    )
    g.add_argument(
        "--window", metavar="START/END", help="ISO-8601 window this run covers"
    )
    g.add_argument(
        "--watermark", metavar="TIME", help="event-time watermark (ISO-8601)"
    )
    g.add_argument(
        "--allowed-lateness",
        metavar="DURATION",
        help="e.g. 15m; late events beyond it count as late",
    )
    g.add_argument("--partition", action="append", default=[], metavar="KEY=VALUE")
    g.add_argument(
        "--dataset-id",
        metavar="ID",
        help="PAIF resource id (default: dataset:<contract dataset>)",
    )


def add_validate_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group(
        "pipeline checks (used with --format paif, also printed in json)"
    )
    g.add_argument(
        "--event-time-column",
        metavar="COL",
        help="enables freshness and late-data checks",
    )
    g.add_argument(
        "--ingest-time-column", metavar="COL", help="arrival time, to measure lateness"
    )
    g.add_argument(
        "--freshness-sla",
        metavar="DURATION",
        help="max age of the newest event, e.g. 2h",
    )
    g.add_argument(
        "--max-late-fraction",
        type=float,
        default=0.0,
        help="late rows tolerated before a finding",
    )
    g.add_argument(
        "--expect-rows", type=int, metavar="N", help="fail unless the row count matches"
    )
    g.add_argument(
        "--row-tolerance",
        type=float,
        default=0.0,
        help="fraction allowed around --expect-rows",
    )
    g.add_argument(
        "--pii-scan",
        action="store_true",
        help="flag columns that look like personal data",
    )
    g.add_argument(
        "--declared-pii",
        default="",
        metavar="COLS",
        help="comma-separated columns already declared as PII",
    )


def _scope(
    args: argparse.Namespace, *, mode: str | None = None, offsets: Any = ()
) -> dict[str, Any]:
    # Without partitions, the dataset is the slice: the family inbox keeps the
    # latest report per tool, command and scope, so validating orders.csv must
    # not replace the findings for payments.csv.
    key = None
    if not args.partition:
        if getattr(args, "dataset_id", None):
            key = args.dataset_id
        elif getattr(args, "file", None):
            key = f"dataset:{_stem(args.file)}"
    return scope_from(
        mode=args.mode or mode,
        window=args.window,
        watermark=args.watermark,
        allowed_lateness=args.allowed_lateness,
        partition=args.partition,
        offsets=offsets,
        key=key,
    )


def _doc(
    args: argparse.Namespace,
    inputs: list[str],
    *,
    mode: str | None = None,
    offsets: Any = (),
) -> PaifDocument:
    return PaifDocument(
        TOOL,
        __version__,
        rule_set_version=__version__,
        command=["statguardian", *sys.argv[1:]],
        inputs=inputs,
        scope=_scope(args, mode=mode, offsets=offsets),
    )


def _finish(
    doc: PaifDocument, args: argparse.Namespace, *, failed: bool | None = None
) -> None:
    doc.write(getattr(args, "output", None))
    if failed is None:
        threshold = getattr(args, "fail_on", "high")
        limit = SEVERITIES.index(threshold)
        failed = any(SEVERITIES.index(f["severity"]) <= limit for f in doc.findings)
    sys.exit(1 if failed else 0)


def enrich_validation(
    doc: PaifDocument,
    args: argparse.Namespace,
    report_dict: dict[str, Any],
    data_path: str,
) -> str:
    """Add the validate/stream report plus the optional pipeline checks."""
    from ._paif_map import add_expected_rows, add_pii, add_time_profile, add_validation

    rid = add_validation(doc, report_dict, data_path=data_path)
    if getattr(args, "dataset_id", None):
        rid = _rename(doc, rid, args.dataset_id)
    rows = report_dict.get("row_count", report_dict.get("records_processed"))
    if args.expect_rows is not None:
        add_expected_rows(
            doc,
            rid,
            rows if isinstance(rows, int) else None,
            args.expect_rows,
            args.row_tolerance,
        )
    needs_frame = args.event_time_column or args.pii_scan
    if needs_frame:
        from .pipeline_checks import read_frame, time_profile

        frame = read_frame(data_path)
        if args.event_time_column:
            window = (doc.scope or {}).get("window") or {}
            profile = time_profile(
                frame,
                args.event_time_column,
                ingest_column=args.ingest_time_column,
                watermark=(doc.scope or {}).get("watermark"),
                allowed_lateness_seconds=(doc.scope or {}).get(
                    "allowed_lateness_seconds"
                ),
                window_start=window.get("start"),
                window_end=window.get("end"),
            )
            add_time_profile(
                doc,
                rid,
                profile,
                sla_seconds=parse_duration(args.freshness_sla),
                max_late_fraction=args.max_late_fraction,
            )
        if args.pii_scan:
            from ._pii import scan_pii

            declared = [c.strip() for c in args.declared_pii.split(",") if c.strip()]
            add_pii(doc, rid, scan_pii(frame), declared)
    return rid


def _rename(doc: PaifDocument, old: str, new: str) -> str:
    """Use the caller's resource id (e.g. to match a dbt model) everywhere."""
    from .paif import fingerprint

    rtype = new.split(":", 1)[0]
    for f in doc.findings:
        if f["resource"]["id"] == old:
            f["resource"]["id"], f["resource"]["type"] = new, rtype
            disc = (
                f["evidence"].get("column", "")
                if isinstance(f.get("evidence"), dict)
                else ""
            )
            f["fingerprint"] = fingerprint(TOOL, f["rule_id"], new, disc)
    for item in doc.checks + doc.counts + doc.freshness:
        if item["resource"] == old:
            item["resource"] = new
    return new


def run_paif_validate(
    args: argparse.Namespace, report: Any, data_path: str, *, mode: str | None = None
) -> None:
    report_dict = json.loads(report.to_json())
    offsets = ()
    if mode == "streaming" and isinstance(report_dict.get("records_processed"), int):
        offsets = [
            {
                "source": f"file:{data_path}",
                "from": 0,
                "to": report_dict["records_processed"],
            }
        ]
    doc = _doc(args, [args.contract, data_path], mode=mode, offsets=offsets)
    with otel_span(
        "statguardian.%s" % ("stream" if mode == "streaming" else "validate"), doc
    ):
        enrich_validation(doc, args, report_dict, data_path)
    failed = not report.passed or (args.fail_on_warning and bool(doc.findings))
    failed = failed or any(f["severity"] == "critical" for f in doc.findings)
    _finish(doc, args, failed=failed)


# -- new commands ------------------------------------------------------------------


def add_parsers(sub: Any) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--format", choices=["paif", "json"], default="paif")
    common.add_argument("--fail-on", choices=list(SEVERITIES), default="high")
    add_scope_args(common)

    scd = sub.add_parser(
        "scd2",
        parents=[common],
        help="Check slowly changing dimension (type 2) integrity",
        description="Overlapping versions, multiple current rows, inverted ranges, gaps and flag mismatches.",
    )
    scd.add_argument("--file", required=True)
    scd.add_argument(
        "--key", required=True, help="business key column(s), comma-separated"
    )
    scd.add_argument("--valid-from", required=True)
    scd.add_argument("--valid-to", required=True)
    scd.add_argument("--current-flag", default=None)

    consent = sub.add_parser(
        "consent",
        parents=[common],
        help="Check rows against consent.v1 records (needs pyconsent)",
        description="Every row's subject must have a consent decision that permits the purpose.",
    )
    consent.add_argument("--file", required=True)
    consent.add_argument("--subject-column", required=True)
    consent.add_argument("--purpose", required=True)
    consent.add_argument("--destination", default=None)
    consent.add_argument(
        "--records", required=True, help="consent.v1 records: JSON array or JSON lines"
    )

    unify = sub.add_parser(
        "unify",
        parents=[common],
        help="Merge a batch and a streaming dataset into one, with reconciliation",
        description="Deduplicates by key, resolves conflicts by version/event time and precedence, "
        "applies watermark and allowed lateness, and checks the counts reconcile.",
    )
    unify.add_argument("--batch", required=True)
    unify.add_argument("--stream", required=True)
    unify.add_argument("--key", required=True, help="key column(s), comma-separated")
    unify.add_argument("--event-time-column", required=True)
    unify.add_argument("--version-column", default=None)
    unify.add_argument(
        "--deleted-column",
        default=None,
        help="boolean column marking deletions (e.g. erasures)",
    )
    unify.add_argument(
        "--precedence",
        choices=["batch_final", "batch", "stream"],
        default="batch_final",
    )
    unify.add_argument(
        "--unified-output",
        required=False,
        help="write the unified dataset (.parquet/.csv/.ndjson)",
    )
    unify.add_argument(
        "--resource-prefix", default="dataset:", help="prefix for resource ids"
    )


def _json_or_paif(
    args: argparse.Namespace, doc: PaifDocument, payload: dict[str, Any]
) -> None:
    if args.format == "json":
        print(json.dumps(payload, indent=2, default=str))
        threshold = SEVERITIES.index(args.fail_on)
        sys.exit(
            1
            if any(SEVERITIES.index(f["severity"]) <= threshold for f in doc.findings)
            else 0
        )
    _finish(doc, args)


def cmd_scd2(args: argparse.Namespace) -> None:
    from ._paif_map import add_scd2
    from .pipeline_checks import read_frame, scd2_integrity

    result = scd2_integrity(
        read_frame(args.file),
        [k.strip() for k in args.key.split(",") if k.strip()],
        args.valid_from,
        args.valid_to,
        current_flag=args.current_flag,
    )
    doc = _doc(args, [args.file], mode="snapshot")
    rid = args.dataset_id or f"dataset:{_stem(args.file)}"
    with otel_span("statguardian.scd2", doc):
        add_scd2(doc, rid, result)
    _json_or_paif(args, doc, result)


def _load_records(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        text = handle.read().strip()
    if not text:
        return []
    if text.startswith("["):
        return list(json.loads(text))
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def cmd_consent(args: argparse.Namespace) -> None:
    from ._paif_map import add_consent
    from .pipeline_checks import consent_coverage, read_frame

    result = consent_coverage(
        read_frame(args.file),
        args.subject_column,
        args.purpose,
        _load_records(args.records),
        destination=args.destination,
    )
    doc = _doc(args, [args.file, args.records])
    rid = args.dataset_id or f"dataset:{_stem(args.file)}"
    with otel_span("statguardian.consent", doc):
        add_consent(doc, rid, result)
    _json_or_paif(args, doc, result)


def cmd_unify(args: argparse.Namespace) -> None:
    from ._paif_map import add_unify
    from .pipeline_checks import read_frame, unify, write_frame

    doc = _doc(args, [args.batch, args.stream], mode="incremental")
    scope = doc.scope or {}
    result = unify(
        read_frame(args.batch),
        read_frame(args.stream),
        [k.strip() for k in args.key.split(",") if k.strip()],
        args.event_time_column,
        version_column=args.version_column,
        watermark=scope.get("watermark"),
        allowed_lateness_seconds=scope.get("allowed_lateness_seconds"),
        precedence=args.precedence,
        deleted_column=args.deleted_column,
    )
    frame = result.pop("frame", None)
    if frame is not None and args.unified_output:
        write_frame(frame, args.unified_output)
    prefix = args.resource_prefix
    out_name = args.dataset_id or "{}{}".format(
        prefix,
        _stem(args.unified_output or "unified"),
    )
    with otel_span("statguardian.unify", doc):
        add_unify(
            doc,
            f"{prefix}{_stem(args.batch)}",
            f"{prefix}{_stem(args.stream)}",
            out_name,
            result,
        )
    _json_or_paif(args, doc, result)


def _stem(path: str) -> str:
    from pathlib import Path

    return Path(path).stem


def cmd_privacy_paif(args: argparse.Namespace, report: Any) -> None:
    from ._paif_map import add_privacy_report

    doc = _doc(
        args,
        list(getattr(args, "declarations", []) or [])
        + ([args.data] if getattr(args, "data", None) else []),
    )
    kind = args.privacy_command
    rid = args.dataset_id or (
        f"dataset:{_stem(args.data)}"
        if getattr(args, "data", None)
        else "privacy:%s" % (getattr(args, "activity", None) or "dsr")
    )
    with otel_span("statguardian.privacy", doc):
        add_privacy_report(doc, report.to_dict(), kind=kind, rid=rid)
        if kind == "columns":
            doc.check("pii", rid, report.passed)
    _finish(doc, args, failed=not report.passed)
