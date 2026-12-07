"""Checks against PyPrivacyCore processing declarations.

Two checks, both reading the ``privacy/processing.yaml`` declarations the
stack's repositories ship:

- :func:`check_columns`: the columns of a dataset that feeds a declared
  processing activity are classified with PyPrivacyCore. A column whose
  personal-data category the activity does not declare is a finding, and so
  is special-category data the activity does not declare.
- :func:`check_dsr_coverage`: every repository the declarations name must be
  reachable by PyDSR, either through a connector or because it checks the
  erasure registry itself. With a PyDSR store, every request must also list
  every declared system.

StatGuardian reports gaps between the declarations and the data or the
requests. It does not decide whether processing is lawful.
Needs ``pip install "statguardian[privacy]"``.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path


def _registry(paths: Sequence[str]):
    try:
        from pyprivacycore import Registry
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError('privacy checks need pyprivacycore: pip install "statguardian[privacy]"') from exc
    return Registry.load(*paths)


@dataclass
class PrivacyFinding:
    rule: str
    subject: str
    message: str


@dataclass
class PrivacyReport:
    passed: bool
    findings: list[PrivacyFinding] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"passed": self.passed, "findings": [asdict(f) for f in self.findings], **self.details}


def check_columns(columns: Iterable[str], declarations: Sequence[str], activity_id: str) -> PrivacyReport:
    """Compare a dataset's columns with one declared processing activity."""
    from pyprivacycore import classify_fields

    registry = _registry(declarations)
    activity = next((a for a in registry.activities if a.id == activity_id), None)
    if activity is None:
        known = ", ".join(sorted(a.id for a in registry.activities)) or "none"
        raise ValueError(f"no processing activity {activity_id!r} in the declarations (declared: {known})")
    declared = set(activity.data_categories)
    findings: list[PrivacyFinding] = []
    classified = []
    for c in classify_fields(list(columns)):
        classified.append({"column": c.field, "category": c.category})
        if c.category == "unclassified" or c.category in declared:
            continue
        if c.special:
            findings.append(
                PrivacyFinding(
                    "privacy.special_category_undeclared",
                    c.field,
                    f"column looks like special-category data ({c.category}); activity {activity_id!r} does not declare it",
                )
            )
        else:
            findings.append(
                PrivacyFinding(
                    "privacy.category_undeclared",
                    c.field,
                    f"column looks like {c.category} data; activity {activity_id!r} declares {sorted(declared)}",
                )
            )
    return PrivacyReport(
        passed=not findings,
        findings=findings,
        details={"activity": activity_id, "declared_categories": sorted(declared), "columns": classified},
    )


def _declared_systems(registry, subject_category: str | None) -> list[str]:
    return sorted(
        {
            a.repository
            for a in registry.activities
            if subject_category is None or subject_category in a.data_subject_categories
        }
    )


def check_dsr_coverage(
    declarations: Sequence[str],
    *,
    connectors: dict | None = None,
    registry_only: Iterable[str] = (),
    store: str | None = None,
    subject_category: str | None = None,
) -> PrivacyReport:
    """Check that PyDSR can reach every declared system.

    ``connectors`` is PyDSR's connector map (system name -> settings).
    ``registry_only`` names systems that honour erasure by reading the
    erasure registry instead of receiving tasks (for example PyReverseETL).
    ``store`` is a PyDSR request store; each request must list every
    declared system.
    """
    registry = _registry(declarations)
    declared = _declared_systems(registry, subject_category)
    findings: list[PrivacyFinding] = []
    reachable = set(registry_only)
    if connectors is not None:
        reachable |= set(connectors)
        findings.extend(
            PrivacyFinding(
                "dsr.system_unreachable",
                system,
                "declared in the processing declarations but has no PyDSR connector and does not read the erasure registry",
            )
            for system in declared
            if system not in reachable
        )
    requests_checked = 0
    if store is not None:
        try:
            from pydsr import RequestStore
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise RuntimeError('--store needs pydsr: pip install "statguardian[privacy]"') from exc
        for request in RequestStore(store).all():
            requests_checked += 1
            # Systems that only read the registry are not dispatched to.
            missing = [s for s in declared if s not in request.systems and s not in set(registry_only)]
            if missing:
                findings.append(
                    PrivacyFinding(
                        "dsr.request_missing_systems",
                        request.request_id,
                        f"{request.request_type} request ({request.status}) does not include {missing}",
                    )
                )
    return PrivacyReport(
        passed=not findings,
        findings=findings,
        details={
            "declared_systems": declared,
            "subject_category": subject_category,
            "requests_checked": requests_checked,
        },
    )


def read_columns(path: str) -> list[str]:
    """Column names of a CSV (header row), JSON lines or Parquet file."""
    p = Path(path)
    if p.suffix == ".csv":
        with p.open(newline="", encoding="utf-8") as handle:
            return next(csv.reader(handle), [])
    if p.suffix in (".jsonl", ".ndjson"):
        with p.open(encoding="utf-8") as handle:
            first = handle.readline()
        return list(json.loads(first)) if first.strip() else []
    if p.suffix == ".parquet":
        import pandas as pd

        return [str(c) for c in pd.read_parquet(p).columns]
    raise ValueError(f"unsupported data file {path}: use .csv, .jsonl or .parquet")
