# StatGuardian

<!-- badges:start -->
[![PyPI Version](https://img.shields.io/pypi/v/statguardian?logo=pypi&logoColor=white)](https://pypi.org/project/statguardian/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/statguardian?label=downloads%2Fmonth&logo=pypi&logoColor=white)](https://pypistats.org/packages/statguardian)
[![Python Versions](https://img.shields.io/pypi/pyversions/statguardian?logo=python&logoColor=white)](https://pypi.org/project/statguardian/)
[![License](https://img.shields.io/github/license/Mullassery/StatGuardian)](https://github.com/Mullassery/StatGuardian/blob/main/LICENSE)

[![CI](https://github.com/Mullassery/StatGuardian/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Mullassery/StatGuardian/actions/workflows/ci.yml)
[![Rust](https://img.shields.io/badge/rust-stable-orange.svg)](https://www.rust-lang.org/)

[![GitHub Stars](https://img.shields.io/github/stars/Mullassery/StatGuardian?style=social)](https://github.com/Mullassery/StatGuardian/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/Mullassery/StatGuardian?style=social)](https://github.com/Mullassery/StatGuardian/forks)
[![Last Commit](https://img.shields.io/github/last-commit/Mullassery/StatGuardian)](https://github.com/Mullassery/StatGuardian/commits/main)
[![Open Issues](https://img.shields.io/github/issues/Mullassery/StatGuardian)](https://github.com/Mullassery/StatGuardian/issues)
<!-- badges:end -->

A Rust-native data quality engine with a declarative contract DSL for schema validation, drift detection, and anomaly detection for Pandas and Polars DataFrames.

> **Not to be confused with pipeline validators like [PyDBTGuard](../PyDBTGuard) or [PyBeamGuard](../PyBeamGuard):** those check pipeline definitions before they run; StatGuardian checks the quality of the *data* at runtime.

## Which project do I need?

Part of the Mullassery open-source family. These tools have similar names — here is the short version of who does what:

| If you need to… | Use |
| --- | --- |
| Build a repository's dependency graph and match it against vulnerability advisories (Python, Rust, Node, containers) | [PyDeepMesh](../PyDeepMesh) |
| Understand *why* a Python dependency exists, who added it, and whether it is actually used | [PyDependencyCheck](../PyDependencyCheck) |
| Statically analyze a **dbt** project (risky tests, test blast radius, cost) | [PyDBTGuard](../PyDBTGuard) |
| Statically analyze **Apache Beam / Dataflow** pipelines (cost, hot keys, reliability) | [PyBeamGuard](../PyBeamGuard) |
| Validate **Airflow** DAGs and dbt runs | [PyAirflowTester](../PyAirflowTester) |
| Simulate cascading-failure **blast radius** across infrastructure, data pipelines, and AI systems | [PyBlastRadius](../PyBlastRadius) |
| Check the **quality of the data itself** at runtime (schema, drift, anomalies) | [StatGuardian](../StatGuardian) |
| Discover **devices, services, and vulnerabilities on a network** | [PyNetworkIntel](../PyNetworkIntel) |
| Discover and score **API security** risk (real traffic, agent/MCP, Cedar policy) | [PyAPICheck](../PyAPICheck) |
| Trace and root-cause **AI agent** failures | [PyAgentHound](../PyAgentHound) |
| Diagnose **RAG retrieval** failures | [PyVectorHound](../PyVectorHound) |
| Orchestrate **local, dependency-aware tasks** (DAG scheduler + content-addressed cache) | [PyTaskWireCheck](../PyTaskWireCheck) |

[Browse all projects →](../Mullassery-profile)

## What it is

StatGuardian validates data at runtime against versionable contracts written in a declarative `.sg` DSL. It catches schema violations, statistical drift, and anomalies before they reach downstream consumers. The core validation and statistics logic run in Rust while providing a Python API for integration into data pipelines.

## Features / Highlights

- **Declarative contracts**: Define schema, quality rules, statistical drift thresholds, and anomaly checks in one `.sg` file.
- **Rust-native execution**: Core checks and statistics execute in compiled Rust for performance.
- **Multi-backend support**: Validate Pandas and Polars DataFrames with the same contract. Delta Lake and Apache Iceberg tables are supported as inputs.
- **Drift detection**: Detect distribution shifts between datasets using PSI and KS tests via the DSL.
- **Anomaly detection**: Identify outliers and duplicates with built-in rules.
- **Blocking controls**: Severity tiers let you mark critical checks as `@blocking` to gate pipeline execution.
- **Detailed reports**: Structured violation messages, scores, and per-check results.

## Who it's for / Use cases

- **Data engineering pipelines**: Enforce contracts on batch or streaming inputs before writes.
- **MLOps/feature pipelines**: Catch schema or distribution drift between training and inference data.
- **ETL/data integration**: Validate external data against agreed schemas and quality thresholds.
- **Data governance**: Version and review contracts alongside code as the source of truth.

## What it is not

- **Not a full observability platform**: Focused on contract-based validation; does not include dashboards/alerting infrastructure beyond returning structured reports.
- **Not a generic testing framework**: Designed for data contract enforcement at runtime and in pipelines.
- **Benchmarks vary**: Performance depends on workload (row count, columns, checks). Run benchmarks against your own data before making comparisons.

## Project status

StatGuardian is in active development. Core features (schema validation, quality rules, drift, anomaly detection, multi-backend DataFrame support) are implemented. Streaming validation (StreamGuard) and additional integrations are documented under development paths; see [docs/ROADMAP_HONEST.md](docs/ROADMAP_HONEST.md) for known limitations and planned work.

## What is tested

**Well**: automated tests run the real code, including failures, against the real database or service it needs. **Partly**: only some paths are tested, or a local stand-in replaces the outside service. **No**: no automated test runs it. Try anything not marked **Well** with your own setup before you rely on it.

| Area | Tested | How | Not tested |
|---|---|---|---|
| Contracts, checks, drift, outliers | **Well** | 153 Rust tests, and Python tests with known answers | Very large tables |
| Pandas and Polars | **Well** | Python tests | No known gap |
| Consent and privacy contracts | **Well** | Python tests | No known gap |
| Lineage from SQL | **Partly** | Rust and Python tests | Unusual SQL |
| HTTP service | **Partly** | Python tests | Heavy use; needs the API extra |
| Databases, Delta Lake, Iceberg, cloud files | **No** | Only small parts | Real tables. The extra `sql-redshift` cannot be installed |

Last checked: 2026-12-23.

## Installation

### From PyPI

```bash
pip install statguardian
```

> **Platform note (2.8.2):** PyPI publishes a macOS arm64 wheel plus an sdist.
> On Linux x86_64, Windows, or macOS Intel, build from source (below) until
> wheels are published for those platforms. See [Install](docs/INSTALL.md).

### From source (Python + Rust)

```bash
pip install maturin
maturin develop
```

### System requirements

- Python 3.9+
- Rust toolchain (for source builds)

## Quick start

```python
import polars as pl
import statguardian

contract = statguardian.DataContract.from_dsl("""
dataset orders {
    schema {
        order_id: string, not_null, unique
        amount:   float,  positive
        status:   string, not_null, enum=["pending","paid","cancelled"]
    }
    quality {
        completeness(order_id) > 0.999
    }
}
""")

df = pl.read_parquet("orders.parquet")
report = statguardian.execute(contract, df)
print(report.summary())
print(f"Passed: {report.passed}")
```

## Usage

Validate a Polars DataFrame against a contract:

```python
import statguardian

contract = statguardian.DataContract.from_dsl("dataset orders { schema { id: string, not_null } }")
report = statguardian.execute(contract, df)
```

Drift detection between reference and incoming data:

```python
report = statguardian.execute(contract, incoming_df, reference=baseline_df)
for d in report.drift_results():
    if not d["passed"]:
        print(f"Drift: {d['column']} PSI={d.get('psi', 0):.4f}")
```

Load a contract from a `.sg` file:

```python
contract = statguardian.DataContract.from_file("contracts/orders.sg")
```

`execute()` accepts Polars, Pandas, PyArrow and Narwhals-compatible eager dataframes. Polars is passed through unchanged; Pandas input requires the optional `pandas` extra (`pip install "statguardian[pandas]"`), while PyArrow is already a base dependency.

### Dataframe inputs

`execute()` accepts Polars, Pandas, PyArrow Tables and other eager dataframes
supported by [Narwhals](https://github.com/narwhals-dev/narwhals). Polars is
passed through with no copy; install the optional converter for Pandas:

```bash
pip install "statguardian[pandas]"
```

```python
import pandas as pd
import statguardian

contract = statguardian.DataContract.from_file("contracts/orders.sg")
report = statguardian.execute(contract, pd.read_parquet("orders.parquet"))
```

## Consent contracts

A `consent { ... }` section validates the `consent.v1` records that travel with events,
profiles and activation rows between MarTech repos. It catches four problems:
- a missing record
- a malformed record
- a stale revision that follows a newer one
- a row processed for a purpose its record does not grant

```
consent {
    column = "consent"
    purpose_column = "purpose"
    @blocking: required
    @blocking: valid_record
    @blocking: purpose_granted
}
```

StatGuardian validates consent metadata; it never decides consent. See
[Contract DSL → consent](docs/contract-dsl.md#consent-optional). Batch validation (`execute`,
the CLI and `/validate`) runs these checks; streaming validation does not yet.

## Privacy declarations

With `pip install "statguardian[privacy]"`, StatGuardian checks data and data-subject
requests against the `privacy/processing.yaml` declarations the stack's repositories
ship ([PyPrivacyCore](https://github.com/Mullassery/PyPrivacyCore) format).

```bash
# Columns whose personal-data category the activity does not declare
statguardian privacy columns --declarations privacy/ \
  --activity pch_profile_unification --data export.csv

# Declared systems PyDSR cannot reach, and requests that leave one out
statguardian privacy dsr-coverage --declarations decl/ \
  --connectors connectors.json --registry-only PyReverseETL \
  --store pydsr.db --subject-category customers
```

| Finding | Meaning |
| --- | --- |
| `privacy.category_undeclared` | A column classifies as a category the activity does not declare |
| `privacy.special_category_undeclared` | The same, for special-category data (health, biometric, ...) |
| `dsr.system_unreachable` | A declared repository has no PyDSR connector and does not read the erasure registry |
| `dsr.request_missing_systems` | A PyDSR request does not include every declared system |

Both commands print JSON and exit `1` when there is a finding. Column classification is
by name only. It finds a `diagnosis` column, not health data hidden in a `notes` column.
The checks compare data and requests with the declarations. They do not decide whether
the processing is lawful.

## HTTP service

```bash
pip install "statguardian[api]"
statguardian serve --contract orders.sg --host 127.0.0.1 --port 8000
```

`POST /validate` accepts `{"entity": {"attributes": {...}}, "strict": true}` and returns
`passed`, `quality_score`, `issues`, and `schema_version` for PyReverseETL's
`StatGuardianClient` and `pyreverseetl execute-activation --statguardian-url`.

- `strict` (default `true`) fails the row on any `error`, `critical` or `blocking`
  violation. This is the gate you want in front of an activation: an out-of-contract
  enum value never reaches the CRM. `strict: false` fails only on blocking
  violations, which matches `ValidationReport.passed`.
- `issues` always lists every violation as `"<severity>: <column>: <message>"`,
  including warnings and anything that did not fail the gate.
- `quality_score` is the report's `health_score` (0.0 to 1.0). `/detect-changes` runs the real schema-evolution diff and reports added/removed/retyped columns with severities.
See [`deploy/README.md`](deploy/README.md) for a Docker Compose deployment.

## Integrations

- **dbt** — `integrations/dbt-statguardian`.
- **Apache Airflow** — `integrations/airflow-statguardian` provides
  `StatGuardianValidateOperator`, which runs a `.sg` contract against a data
  path and fails the task when validation does not pass.

## Documentation

- [Documentation index](docs/README.md)
- [Contract DSL](docs/contract-dsl.md)
- [Install](docs/INSTALL.md)
- [Project status](docs/STATUS.md)
- [Comparison](docs/COMPARISON.md)
- [CLI documentation](docs/CLI.md)
- [StreamGuard (streaming validation)](docs/STREAMGUARD.md)
- [Format compatibility](docs/FORMAT_COMPATIBILITY.md)
- [dbt integration](docs/DBT_INTEGRATION.md)
- [Benchmarking](docs/bench/benchmark.py)
- [Honest roadmap & limitations](docs/ROADMAP_HONEST.md)

## Known issues and deferred work

**Blocked / failed:**
- Runtime Docker validation (daemon unavailable here).
- Streaming bounded-memory regression; reproducible benchmarks.

**Rejected / deferred:**
- Dashboards/alerting platform.

Full shipped/blocked/rejected detail: [`docs/internal/QUEUE_STATUS.md`](docs/internal/QUEUE_STATUS.md).

## Contributing

Contributions are welcome. Please review [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on development setup, code style, and testing.

## Which family tools are here: `statguardian family`

StatGuardian is one of the 16 tools of the Data Pipeline Reliability & Quality family, which hand
findings to each other as PAIF 1.0 files ([who owns what](https://github.com/Mullassery/PyTaskWireCheck/blob/main/docs/family/ownership.md)).
`statguardian family` shows, from what is on this machine:

- which of the other tools are installed (in this Python environment, or on `PATH`), their
  versions and what each one covers; a tool found on `PATH` that cannot run is reported as
  broken, with the reason;
- which pipeline phases none of the installed tools covers, and which tool would;
- each tool's newest report in the findings inbox (`PAIF_OUTPUT_DIR`, or `--inbox DIR`):
  when it ran, which command, and how many findings of each severity.

```bash
statguardian family              # readable report
statguardian family --json       # family-report/1 JSON
statguardian family --no-probe   # do not run '<tool> --version' on the tools found
```

It exits 0, or 2 when `--inbox` names a directory that does not exist. Every PAIF report StatGuardian writes carries the
same view, without running anything, under `provenance.family`; `PAIF_FAMILY=0` leaves it
out.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details.
