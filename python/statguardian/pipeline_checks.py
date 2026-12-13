"""Pipeline-shape checks: freshness, late data, SCD2 integrity, consent, and
batch/stream unification.

Each function takes Polars frames and returns plain dicts (so they are easy to
test and to turn into PAIF). None of them prints, exits or writes files; the
CLI does that. Evidence never includes row values, only counts, column names
and hashed subject references.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import polars as pl

from .paif import iso, parse_time

UTC = _dt.timezone.utc


# -- reading -----------------------------------------------------------------


def read_frame(path: str) -> pl.DataFrame:
    """Read CSV, Parquet, NDJSON/JSON-lines or a JSON array into Polars."""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == ".parquet":
        return pl.read_parquet(p)
    if suffix == ".csv":
        return pl.read_csv(p, try_parse_dates=True)
    if suffix in (".ndjson", ".jsonl"):
        return pl.read_ndjson(p)
    if suffix == ".json":
        text = p.read_text(encoding="utf-8").lstrip()
        return pl.read_json(p) if text.startswith("[") else pl.read_ndjson(p)
    if suffix in (".arrow", ".ipc", ".feather"):
        return pl.read_ipc(p)
    raise ValueError(
        f"unsupported file type for this check: {path} (use csv/parquet/ndjson/json/ipc)"
    )


def _as_datetime(df: pl.DataFrame, column: str) -> pl.Series:
    if column not in df.columns:
        raise ValueError(f"column {column!r} not found (have: {', '.join(df.columns)})")
    series = df.get_column(column)
    if series.dtype == pl.Date:
        series = series.cast(pl.Datetime("us"))
    elif series.dtype == pl.String:
        series = series.str.to_datetime(strict=False, time_zone="UTC")
    elif not isinstance(series.dtype, pl.Datetime):
        raise ValueError(f"column {column!r} is {series.dtype}, not a date/time")
    if isinstance(series.dtype, pl.Datetime) and series.dtype.time_zone is None:
        series = series.dt.replace_time_zone("UTC")
    return series.dt.convert_time_zone("UTC")


def _ts(value: Any) -> _dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return parse_time(str(value))


# -- freshness & late data -------------------------------------------------------


def time_profile(
    df: pl.DataFrame,
    event_column: str,
    *,
    ingest_column: str | None = None,
    watermark: str | None = None,
    allowed_lateness_seconds: int | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
) -> dict[str, Any]:
    """Event-time profile of a frame: freshness inputs and late-data counts.

    * ``late``: rows whose ingest time trails event time by more than the
      allowed lateness (needs ``ingest_column``).
    * ``behind_watermark``: rows with event time before ``watermark - lateness``,
      which a streaming engine would drop or must reprocess.
    * ``outside_window``: rows outside ``[window_start, window_end)``, i.e.
      late arrivals that belong to an earlier window.
    """
    events = _as_datetime(df, event_column)
    lateness = _dt.timedelta(seconds=allowed_lateness_seconds or 0)
    out: dict[str, Any] = {
        "rows": df.height,
        "null_event_time": int(events.null_count()),
        "min_event_time": iso(events.min()),
        "max_event_time": iso(events.max()),
    }
    if ingest_column:
        ingest = _as_datetime(df, ingest_column)
        delay = (ingest - events).dt.total_seconds()
        out["late"] = int((delay > lateness.total_seconds()).sum())
        out["max_delay_seconds"] = None if delay.max() is None else int(delay.max())
        out["max_ingest_time"] = iso(ingest.max())
    mark = _ts(watermark)
    if mark is not None:
        cutoff = mark - lateness
        out["behind_watermark"] = int((events < cutoff).sum())
        out["watermark"] = iso(mark)
        max_event = _ts(events.max())
        out["watermark_lag_seconds"] = (
            None if max_event is None else int((mark - max_event).total_seconds())
        )
    start, end = _ts(window_start), _ts(window_end)
    if start is not None or end is not None:
        outside = pl.Series([False] * df.height)
        if start is not None:
            outside = outside | (events < start)
        if end is not None:
            outside = outside | (events >= end)
        out["outside_window"] = int(outside.fill_null(False).sum())
    return out


# -- SCD type 2 -----------------------------------------------------------------


def scd2_integrity(
    df: pl.DataFrame,
    key: Sequence[str],
    valid_from: str,
    valid_to: str,
    *,
    current_flag: str | None = None,
) -> dict[str, Any]:
    """Integrity of a slowly changing dimension (type 2) table.

    Reports counts of: inverted ranges (``valid_from >= valid_to``), overlapping
    versions for one key, gaps between consecutive versions, keys with more
    than one open/current row, keys with no current row, and rows whose
    current flag disagrees with an open ``valid_to``.
    """
    for col in [*key, valid_from, valid_to]:
        if col not in df.columns:
            raise ValueError(
                f"column {col!r} not found (have: {', '.join(df.columns)})"
            )
    frame = df.with_columns(
        _as_datetime(df, valid_from).alias("__from"),
        _as_datetime(df, valid_to).alias("__to"),
    ).sort([*key, "__from"])
    open_end = pl.col("__to").is_null()
    is_current = pl.col(current_flag).cast(pl.Boolean) if current_flag else open_end
    frame = frame.with_columns(
        open_end.alias("__open"),
        is_current.fill_null(False).alias("__current"),
        pl.col("__to").shift(1).over(key).alias("__prev_to"),
        pl.col("__from").shift(1).over(key).alias("__prev_from"),
    )
    inverted = frame.filter(
        pl.col("__to").is_not_null() & (pl.col("__from") >= pl.col("__to"))
    ).height
    has_prev = pl.col("__prev_from").is_not_null()
    overlaps = frame.filter(
        has_prev
        & (pl.col("__prev_to").is_null() | (pl.col("__from") < pl.col("__prev_to")))
    ).height
    gaps = frame.filter(
        has_prev
        & pl.col("__prev_to").is_not_null()
        & (pl.col("__from") > pl.col("__prev_to"))
    ).height
    per_key = frame.group_by(key).agg(pl.col("__current").sum().alias("current"))
    multiple_current = per_key.filter(pl.col("current") > 1).height
    no_current = per_key.filter(pl.col("current") == 0).height
    flag_mismatch = (
        frame.filter(pl.col("__current") != pl.col("__open")).height
        if current_flag
        else 0
    )
    return {
        "rows": df.height,
        "keys": per_key.height,
        "inverted_ranges": inverted,
        "overlapping_versions": overlaps,
        "gaps": gaps,
        "keys_with_multiple_current": multiple_current,
        "keys_without_current": no_current,
        "current_flag_mismatch": flag_mismatch,
    }


# -- consent -------------------------------------------------------------------


def subject_ref(subject_id: str, key: bytes) -> str:
    """A keyed hash of a subject id: stable for joins, useless for lookup."""
    return (
        "hmac-sha256:"
        + hmac.new(key, subject_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    )


def consent_coverage(
    df: pl.DataFrame,
    subject_column: str,
    purpose: str,
    records: Iterable[Mapping[str, Any]],
    *,
    destination: str | None = None,
    hash_key: bytes = b"statguardian",
    max_refs: int = 20,
) -> dict[str, Any]:
    """Rows whose subject lacks a permitting consent decision for ``purpose``.

    Decisions come from ``pyconsent.evaluate`` so every repo answers the same
    question the same way. A subject with no record is ``UNKNOWN`` and does
    not permit. Only hashed subject references are returned.
    """
    try:
        from pyconsent import evaluate
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            'consent checks need pyconsent: pip install "statguardian[consent]"'
        ) from exc
    if subject_column not in df.columns:
        raise ValueError(f"column {subject_column!r} not found")
    latest: dict[str, Mapping[str, Any]] = {}
    for rec in records:
        sid = str(rec.get("subject_id", ""))
        prev = latest.get(sid)
        if prev is None or int(rec.get("consent_revision", 0)) >= int(
            prev.get("consent_revision", 0)
        ):
            latest[sid] = rec
    outcomes: dict[str, int] = {}
    blocked_subjects: dict[str, int] = {}
    decisions: dict[str, Any] = {}
    for sid in df.get_column(subject_column).cast(pl.String).to_list():
        if sid is None:
            outcomes["missing_subject"] = outcomes.get("missing_subject", 0) + 1
            continue
        decision = decisions.get(sid)
        if decision is None:
            decision = evaluate(latest.get(sid), purpose, destination)
            decisions[sid] = decision
        outcomes[decision.outcome] = outcomes.get(decision.outcome, 0) + 1
        if not decision.permits:
            blocked_subjects[sid] = blocked_subjects.get(sid, 0) + 1
    blocked_rows = sum(blocked_subjects.values()) + outcomes.get("missing_subject", 0)
    return {
        "rows": df.height,
        "purpose": purpose,
        "destination": destination,
        "outcomes": dict(sorted(outcomes.items())),
        "rows_without_consent": blocked_rows,
        "subjects_without_consent": len(blocked_subjects),
        "subject_refs": sorted(subject_ref(s, hash_key) for s in blocked_subjects)[
            :max_refs
        ],
    }


# -- batch + stream unification ------------------------------------------------------


def unify(
    batch: pl.DataFrame,
    stream: pl.DataFrame,
    key: Sequence[str],
    event_column: str,
    *,
    version_column: str | None = None,
    watermark: str | None = None,
    allowed_lateness_seconds: int | None = None,
    precedence: str = "batch_final",
    deleted_column: str | None = None,
) -> dict[str, Any]:
    """Merge a batch view and a streaming view into one dataset.

    Rules, applied in order:

    1. Schemas must agree: a shared column with different types is an error
       (the frames are not merged), and columns present on one side only are
       added as nulls on the other and reported.
    2. Stream rows with event time before ``watermark - allowed_lateness`` are
       dropped as too late (counted as ``dropped_late``), unless the batch
       side has no row for that key, in which case they are kept and counted
       as ``late_recovered``: losing data is worse than late data.
    3. Duplicates by key are resolved by ``version_column`` (highest wins),
       else by event time (latest wins). Ties go to the side named by
       ``precedence``: ``batch_final`` (batch wins for windows the watermark
       has closed, stream for open ones), ``batch`` or ``stream``.
    4. Rows marked deleted (``deleted_column`` true) win and are then removed,
       so a stream deletion (e.g. a DSR erasure) also removes the batch row.

    Returns the unified frame plus counts that must reconcile:
    ``batch_rows + stream_rows - dropped_late - superseded - deleted == output_rows``.
    """
    if precedence not in ("batch_final", "batch", "stream"):
        raise ValueError("precedence must be batch_final, batch or stream")
    for side, frame in (("batch", batch), ("stream", stream)):
        missing = [c for c in [*key, event_column] if c not in frame.columns]
        if missing:
            raise ValueError(
                f"{side} is missing key/event column(s): {', '.join(missing)}"
            )

    type_mismatches = [
        {"column": c, "batch": str(batch.schema[c]), "stream": str(stream.schema[c])}
        for c in batch.columns
        if c in stream.columns and batch.schema[c] != stream.schema[c]
    ]
    # Event-time columns may legitimately differ only in parsing (string vs
    # datetime); normalise those before deciding.
    normalised = {event_column}
    if version_column:
        normalised.add(version_column)
    hard_mismatches = [m for m in type_mismatches if m["column"] not in normalised]
    only_batch = [c for c in batch.columns if c not in stream.columns]
    only_stream = [c for c in stream.columns if c not in batch.columns]
    result: dict[str, Any] = {
        "batch_rows": batch.height,
        "stream_rows": stream.height,
        "type_mismatches": type_mismatches,
        "columns_only_in_batch": only_batch,
        "columns_only_in_stream": only_stream,
    }
    if hard_mismatches:
        result.update({"merged": False, "frame": None})
        return result

    b = batch.with_columns(_as_datetime(batch, event_column).alias(event_column))
    s = stream.with_columns(_as_datetime(stream, event_column).alias(event_column))
    for frame_cols, other in ((only_stream, "b"), (only_batch, "s")):
        if frame_cols:
            target = b if other == "b" else s
            source = stream if other == "b" else batch
            target = target.with_columns(
                [pl.lit(None, dtype=source.schema[c]).alias(c) for c in frame_cols]
            )
            if other == "b":
                b = target
            else:
                s = target
    columns = list(b.columns)
    s = s.select(columns)
    b = b.with_columns(pl.lit("batch").alias("__side"))
    s = s.with_columns(pl.lit("stream").alias("__side"))

    mark = _ts(watermark)
    lateness = _dt.timedelta(seconds=allowed_lateness_seconds or 0)
    dropped_late = late_recovered = 0
    if mark is not None:
        # Only rows that are both too late and already covered by the batch
        # side are dropped; a late row for a key the batch never saw is kept.
        cutoff = mark - lateness
        batch_keys = (
            b.select(list(key)).unique().with_columns(pl.lit(True).alias("__in_batch"))
        )
        s = s.join(batch_keys, on=list(key), how="left").with_columns(
            pl.col("__in_batch").fill_null(False),
            (pl.col(event_column) < cutoff).fill_null(False).alias("__late"),
        )
        dropped_late = s.filter(pl.col("__late") & pl.col("__in_batch")).height
        late_recovered = s.filter(pl.col("__late") & ~pl.col("__in_batch")).height
        s = s.filter(~(pl.col("__late") & pl.col("__in_batch"))).drop(
            ["__in_batch", "__late"]
        )
    combined = pl.concat([b, s], how="vertical_relaxed")

    if precedence == "batch_final" and mark is not None:
        closed = pl.col(event_column) < (mark - lateness)
        side_rank = (
            pl.when(closed)
            .then(pl.col("__side") == "batch")
            .otherwise(pl.col("__side") == "stream")
        )
    else:
        side_rank = pl.col("__side") == (
            "stream" if precedence == "stream" else "batch"
        )
    sort_cols = [version_column] if version_column else []
    sort_cols.append(event_column)
    combined = combined.with_columns(side_rank.cast(pl.Int8).alias("__prefer"))
    ordered = combined.sort([*sort_cols, "__prefer"], descending=True, nulls_last=True)
    deduped = ordered.unique(subset=list(key), keep="first", maintain_order=True)
    superseded = combined.height - deduped.height
    conflicts = (
        combined.group_by(list(key))
        .agg(pl.col("__side").n_unique().alias("sides"))
        .filter(pl.col("sides") > 1)
        .height
    )
    deleted = 0
    if deleted_column and deleted_column in deduped.columns:
        mask = deduped.get_column(deleted_column).cast(pl.Boolean).fill_null(False)
        deleted = int(mask.sum())
        deduped = deduped.filter(~mask)
    out = deduped.drop(["__side", "__prefer"]).sort(list(key))
    keys_batch = b.select(list(key)).unique()
    keys_stream = s.select(list(key)).unique()
    result.update(
        {
            "merged": True,
            "frame": out,
            "output_rows": out.height,
            "dropped_late": dropped_late,
            "late_recovered": late_recovered,
            "superseded": superseded,
            "deleted": deleted,
            "keys_in_both": keys_batch.join(
                keys_stream, on=list(key), how="semi"
            ).height,
            "keys_only_batch": keys_batch.join(
                keys_stream, on=list(key), how="anti"
            ).height,
            "keys_only_stream": keys_stream.join(
                keys_batch, on=list(key), how="anti"
            ).height,
            "conflicting_keys": conflicts,
            "max_event_time": iso(out.get_column(event_column).max())
            if out.height
            else None,
        }
    )
    expected = batch.height + stream.height - dropped_late - superseded - deleted
    result["reconciles"] = expected == out.height
    result["expected_output_rows"] = expected
    return result


def write_frame(frame: pl.DataFrame, path: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    suffix = p.suffix.lower()
    if suffix == ".parquet":
        frame.write_parquet(p)
    elif suffix == ".csv":
        frame.write_csv(p)
    elif suffix in (".ndjson", ".jsonl"):
        frame.write_ndjson(p)
    else:
        raise ValueError("--output must end in .parquet, .csv, .ndjson or .jsonl")


def frame_columns(df: pl.DataFrame) -> list[str]:
    return list(df.columns)
