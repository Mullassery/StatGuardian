"""
statguardian CLI — validate data files against contracts from the terminal.

Supports local files, Delta Lake, and Apache Iceberg tables.
For cloud storage (S3/GCS/Azure), SQL databases, and Spark, use the Python API.

Usage:
    statguardian validate --contract contract.sg --file data.parquet [OPTIONS]
    statguardian stream   --contract contract.sg --file events.ndjson [OPTIONS]
    statguardian check   --contract contract.sg

Supported file formats:
    Parquet, CSV, JSON, Avro, ORC, Arrow IPC, Delta Lake (_delta_log/), Iceberg (metadata/)

For more information: statguardian --help
Full documentation: https://github.com/Mullassery/StatGuardian/blob/main/docs/CLI.md
"""

import argparse
import contextlib
import sys

from . import __version__, _family


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="statguardian",
        description="statguardian data quality engine",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"statguardian {__version__}",
    )
    sub = parser.add_subparsers(dest="command")

    # statguardian validate
    validate = sub.add_parser(
        "validate",
        help="Validate a data file against a contract",
        description="Validate data against a StatGuard contract. Supports Parquet, CSV, JSON, Avro, ORC, Arrow IPC, Delta Lake, and Iceberg."
    )
    validate.add_argument(
        "--contract",
        required=True,
        metavar="PATH",
        help="Path to .sg DSL contract file"
    )
    validate.add_argument(
        "--file",
        required=True,
        metavar="PATH",
        help="Path to data file or table directory (auto-detected format: parquet/csv/json/avro/orc/ipc/_delta_log/metadata)"
    )
    validate.add_argument(
        "--reference",
        default=None,
        metavar="PATH",
        help="Optional reference data file for drift detection (same formats as --file)"
    )
    validate.add_argument(
        "--format",
        choices=["summary", "json", "prometheus", "paif"],
        default="summary",
        help="Output format (default: summary). 'json' for parsing, 'prometheus' for scraping, "
             "'paif' for the family's Pipeline Assurance Interchange Format."
    )
    validate.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Exit with code 1 if any violation found (default: only blocking violations cause failure)"
    )
    from ._paif_cli import add_scope_args, add_validate_args

    add_scope_args(validate)
    add_validate_args(validate)

    # statguardian check
    check = sub.add_parser(
        "check",
        help="Syntax-check a DSL contract file",
        description="Check a StatGuard contract for syntax errors without validating data."
    )
    check.add_argument(
        "--contract",
        required=True,
        metavar="PATH",
        help="Path to .sg DSL contract file"
    )

    # statguardian stream
    stream = sub.add_parser(
        "stream",
        help="Incrementally validate an NDJSON file (StreamGuard)",
        description="Validate newline-delimited JSON (NDJSON) record-by-record with "
                     "bounded memory. Records are buffered into micro-batches and run "
                     "through the same engine as `validate`."
    )
    stream.add_argument("--contract", required=True, metavar="PATH",
                        help="Path to .sg DSL contract file")
    stream.add_argument("--file", required=True, metavar="PATH",
                        help="Path to an NDJSON file (one JSON object per line)")
    stream.add_argument("--batch-size", type=int, default=1000, metavar="N",
                        help="Records per validation micro-batch (default: 1000)")
    stream.add_argument("--max-records", type=int, default=None, metavar="N",
                        help="Stop after reading N records (default: unbounded)")
    stream.add_argument("--max-record-bytes", type=int, default=None, metavar="N",
                        help="Per-line byte cap (default: 8 MiB)")
    stream.add_argument("--malformed", choices=["fail_fast", "skip", "collect"], default="collect",
                        help="Handling for malformed/oversized lines (default: collect)")
    stream.add_argument("--collect-max", type=int, default=100, metavar="N",
                        help="Max malformed diagnostics retained when collecting (default: 100)")
    stream.add_argument("--format", choices=["summary", "json", "prometheus", "paif"], default="summary",
                        help="Output format (default: summary); 'paif' for PAIF")
    stream.add_argument("--fail-on-warning", action="store_true",
                        help="Exit with code 1 if any finding is present (default: only blocking)")
    stream.add_argument("--allow-raw-diagnostics", action="store_true",
                        help="Attach raw line previews to malformed diagnostics (off by default)")
    add_scope_args(stream)
    add_validate_args(stream)

    serve = sub.add_parser(
        "serve",
        help="Run the local StatGuardian HTTP service",
        description="Expose /validate for PyReverseETL's StatGuardianClient."
    )
    serve.add_argument("--contract", required=True, metavar="PATH", help="Contract .sg file")
    serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: loopback)")
    serve.add_argument("--port", type=int, default=8000, help="Port (default: 8000)")

    # statguardian dbt
    dbt = sub.add_parser(
        "dbt",
        help="Validate dbt models against StatGuard contracts",
        description="Companion CLI for integrations/dbt-statguardian/. Reads a compiled "
                     "dbt project's manifest.json and runs StatGuard contracts against "
                     "models tagged with meta.statguardian_contract."
    )
    dbt_sub = dbt.add_subparsers(dest="dbt_command")

    dbt_validate = dbt_sub.add_parser(
        "validate",
        help="Run StatGuard contracts against contracted dbt models",
    )
    dbt_validate.add_argument("--project-dir", default=".", metavar="PATH",
                               help="dbt project directory (default: current directory)")
    dbt_validate.add_argument("--profiles-dir", default=None, metavar="PATH",
                               help="Directory containing profiles.yml (default: $DBT_PROFILES_DIR or ~/.dbt)")
    dbt_validate.add_argument("--profile", default=None,
                               help="Profile name (default: read from dbt_project.yml)")
    dbt_validate.add_argument("--target", default=None,
                               help="Target name (default: profile's default target)")
    dbt_validate.add_argument("--write-results", action="store_true",
                               help="Write results into <schema>_statguardian.contract_validations "
                                    "so dbt's statguardian.contract_passed test can see them")
    dbt_validate.add_argument("--results-schema", default=None,
                               help="Override the schema results are written to "
                                    "(default: <target schema>_statguardian)")
    dbt_validate.add_argument("--fail-on-warning", action="store_true",
                               help="Exit non-zero if any violation found, not just contract failures")

    # statguardian privacy
    privacy = sub.add_parser(
        "privacy",
        help="Check data and DSR coverage against PyPrivacyCore declarations",
        description="Compare datasets and PyDSR requests with privacy/processing.yaml "
                    "declarations. Needs statguardian[privacy].",
    )
    privacy_sub = privacy.add_subparsers(dest="privacy_command")
    columns = privacy_sub.add_parser(
        "columns", help="flag columns whose personal-data category the activity does not declare"
    )
    columns.add_argument("--declarations", action="append", required=True, metavar="PATH",
                         help="declaration file or directory (repeatable)")
    columns.add_argument("--activity", required=True, help="processing activity id the data feeds")
    source = columns.add_mutually_exclusive_group(required=True)
    source.add_argument("--data", metavar="PATH", help="CSV, JSON lines or Parquet file")
    source.add_argument("--columns", help="comma-separated column names")
    coverage = privacy_sub.add_parser(
        "dsr-coverage", help="check that PyDSR reaches every declared system"
    )
    coverage.add_argument("--declarations", action="append", required=True, metavar="PATH",
                          help="declaration file or directory (repeatable)")
    coverage.add_argument("--connectors", metavar="PATH", help="PyDSR connectors.json")
    coverage.add_argument("--registry-only", action="append", default=[], metavar="SYSTEM",
                          help="a system that reads the erasure registry instead of receiving tasks")
    coverage.add_argument("--store", metavar="PATH", help="PyDSR request store; every request must list every declared system")
    coverage.add_argument("--subject-category", help="only activities for this data-subject category")
    for privacy_parser in (columns, coverage):
        privacy_parser.add_argument("--format", choices=["json", "paif"], default="json")
        add_scope_args(privacy_parser)

    from ._paif_cli import add_parsers as _add_pipeline_parsers

    _add_pipeline_parsers(sub)

    family_parser = sub.add_parser("family", help=_family.HELP)
    _family.configure_parser(family_parser)

    args = parser.parse_args()

    if args.command == "family":
        sys.exit(_family.run_args(args, "StatGuardian"))
    if args.command == "check":
        _cmd_check(args)
    elif args.command == "serve":
        from .server import create_app

        try:
            import uvicorn
        except ImportError:
            print(
                '✗ Error: FastAPI/uvicorn required; install with `pip install "statguardian[api]"`',
                file=sys.stderr,
            )
            sys.exit(2)
        uvicorn.run(create_app(args.contract), host=args.host, port=args.port)
    elif args.command == "validate":
        _cmd_validate(args)
    elif args.command == "stream":
        _cmd_stream(args)
    elif args.command == "privacy":
        _cmd_privacy(args, privacy)
    elif args.command in ("scd2", "consent", "unify"):
        from . import _paif_cli

        try:
            getattr(_paif_cli, "cmd_" + args.command)(args)
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"✗ Error: {exc}", file=sys.stderr)
            sys.exit(2)
    elif args.command == "dbt":
        if args.dbt_command == "validate":
            from statguardian._dbt import cmd_dbt_validate
            cmd_dbt_validate(args)
        else:
            dbt.print_help()
            sys.exit(1)
    else:
        parser.print_help()
        sys.exit(1)


def _cmd_privacy(args, parser) -> None:
    import json

    from . import privacy

    try:
        if args.privacy_command == "columns":
            cols = (
                [c.strip() for c in args.columns.split(",") if c.strip()]
                if args.columns
                else privacy.read_columns(args.data)
            )
            report = privacy.check_columns(cols, args.declarations, args.activity)
        elif args.privacy_command == "dsr-coverage":
            connectors = None
            if args.connectors:
                with open(args.connectors, encoding="utf-8") as handle:
                    connectors = json.load(handle)
            report = privacy.check_dsr_coverage(
                args.declarations,
                connectors=connectors,
                registry_only=args.registry_only,
                store=args.store,
                subject_category=args.subject_category,
            )
        else:
            parser.print_help()
            sys.exit(1)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"✗ Error: {exc}", file=sys.stderr)
        sys.exit(2)
    if args.format == "paif":
        from ._paif_cli import cmd_privacy_paif

        cmd_privacy_paif(args, report)
    print(json.dumps(report.to_dict(), indent=2))
    sys.exit(0 if report.passed else 1)


def _cmd_check(args) -> None:
    from statguardian import validate_dsl
    from statguardian._dsl_validator import validate_dsl_contract
    try:
        with open(args.contract) as f:
            dsl = f.read()
        is_valid, error = validate_dsl_contract(dsl)
        if not is_valid:
            print(f"✗ DSL error: {error}", file=sys.stderr)
            sys.exit(1)
        name = validate_dsl(dsl)
        print(f"✓ DSL valid — dataset: {name}")
    except Exception as e:
        print(f"✗ DSL error: {e}", file=sys.stderr)
        sys.exit(1)


def _cmd_stream(args) -> None:
    from statguardian import DataContract, execute_stream_ndjson
    from statguardian._dsl_validator import validate_dsl_contract
    try:
        with open(args.contract) as f:
            dsl = f.read()
        is_valid, error = validate_dsl_contract(dsl)
        if not is_valid:
            print(f"✗ Contract error: {error}", file=sys.stderr)
            sys.exit(2)
        contract = DataContract.from_file(args.contract)
        report = execute_stream_ndjson(
            contract,
            args.file,
            batch_size=args.batch_size,
            max_records=args.max_records,
            max_record_bytes=args.max_record_bytes,
            malformed=args.malformed,
            collect_max=args.collect_max,
            allow_raw_diagnostics=args.allow_raw_diagnostics,
        )
    except Exception as e:
        print(f"✗ Error: {e}", file=sys.stderr)
        sys.exit(2)

    # Diagnostics go to stderr; the machine report goes to stdout.
    for m in report.malformed():
        print(f"[malformed record {m['record']}: {m['kind']}] {m['reason']}", file=sys.stderr)

    if args.format == "paif":
        from ._paif_cli import run_paif_validate

        try:
            run_paif_validate(args, report, args.file, mode="streaming")
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"✗ Error: {exc}", file=sys.stderr)
            sys.exit(2)

    try:
        if args.format == "json":
            print(report.to_json_pretty())
        elif args.format == "prometheus":
            print(report.to_prometheus())
        else:
            print(report.summary())
    except BrokenPipeError:
        # Downstream (e.g. `head`) closed the pipe; exit quietly without a traceback.
        with contextlib.suppress(Exception):
            sys.stdout.close()
        sys.exit(2)

    sys.exit(report.exit_code(args.fail_on_warning))


def _cmd_validate(args) -> None:
    from statguardian import DataContract, execute_file
    from statguardian._dsl_validator import validate_dsl_contract
    try:
        with open(args.contract) as f:
            dsl = f.read()
        is_valid, error = validate_dsl_contract(dsl)
        if not is_valid:
            print(f"✗ Contract error: {error}", file=sys.stderr)
            sys.exit(2)
        contract = DataContract.from_file(args.contract)
        report   = execute_file(contract, args.file, args.reference)
    except Exception as e:
        print(f"✗ Error: {e}", file=sys.stderr)
        sys.exit(2)

    if args.format == "paif":
        from ._paif_cli import run_paif_validate

        try:
            run_paif_validate(args, report, args.file)
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"✗ Error: {exc}", file=sys.stderr)
            sys.exit(2)
    if args.format == "json":
        print(report.to_json_pretty())
    elif args.format == "prometheus":
        print(report.to_prometheus())
    else:
        print(report.summary())

    fail = not report.passed
    if args.fail_on_warning:
        fail = fail or report.violation_count > 0

    sys.exit(1 if fail else 0)
