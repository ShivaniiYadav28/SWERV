"""Export real dispatch creation counts without changing synthetic training."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from pymongo import MongoClient


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WORKSPACE_ROOT.parents[1]
REAL_OUTPUT_DIR = WORKSPACE_ROOT / "data" / "real"
REAL_PROVENANCE_VALUES = {"real", "operational", "production", "live"}
MINIMUM_COVERAGE_HOURS = 365 * 24
MINIMUM_TRAIN_ROWS = 200
MINIMUM_VALIDATION_ROWS = 24 * 7
MINIMUM_TEST_ROWS = 24 * 7
HOURS_PER_DAY = 24
HOURS_PER_WEEK = 24 * 7
FEATURE_COLUMNS = [
    "hour_of_day",
    "day_of_week",
    "month",
    "is_weekend",
    "previous_hour_demand",
    "previous_day_same_hour_demand",
    "previous_week_same_hour_demand",
    "previous_24_hour_average",
]
SOURCE_PROJECTION = {
    "_id": 1,
    "createdAt": 1,
    "dataSource": 1,
    "data_source": 1,
    "source": 1,
    "provenance": 1,
    "mode": 1,
    "isDemo": 1,
    "isSynthetic": 1,
}


def parse_utc_hour(value: str, argument_name: str) -> datetime:
    """Parse an explicit timezone-aware ISO timestamp aligned to a UTC hour."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{argument_name} must be a timezone-aware ISO timestamp.") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{argument_name} must include a timezone.")
    parsed = parsed.astimezone(timezone.utc)
    if parsed.minute or parsed.second or parsed.microsecond:
        raise ValueError(f"{argument_name} must be aligned to a UTC hour.")
    return parsed


def get_connection_settings() -> tuple[str, str | None]:
    """Load MongoDB configuration from the existing backend environment."""
    backend_env = PROJECT_ROOT / "backend" / ".env"
    load_dotenv(backend_env, override=False)
    mongo_uri = os.getenv("MONGO_URI", "").strip()
    if not mongo_uri or mongo_uri == "your_mongodb_connection_string":
        raise RuntimeError(
            "MONGO_URI is not configured in the environment or backend/.env."
        )
    return mongo_uri, os.getenv("MONGO_DATABASE") or None


def _record_provenance(record: dict[str, Any]) -> str:
    source_values = [
        str(record.get(field, "")).strip().lower()
        for field in ("dataSource", "data_source", "source", "provenance", "mode")
        if record.get(field) not in (None, "")
    ]
    synthetic_values = {"synthetic", "synthetic_demo", "synthetic-demo", "demo"}
    if (
        record.get("isDemo") is True
        or record.get("isSynthetic") is True
        or any(
            value in synthetic_values or "synthetic" in value or "demo" in value
            for value in source_values
        )
    ):
        return "synthetic_or_demo"
    if source_values and all(value in REAL_PROVENANCE_VALUES for value in source_values):
        return "real"
    return "unknown"


def fetch_dispatch_creation_records(
    mongo_uri: str,
    database_name: str | None,
    coverage_start: datetime,
    coverage_end: datetime,
) -> tuple[list[dict[str, Any]], int, int, dict[str, int]]:
    """Read only dispatch IDs, creation timestamps, and synthetic markers."""
    client = MongoClient(mongo_uri, serverSelectionTimeoutMS=8000)
    try:
        database = (
            client[database_name]
            if database_name
            else client.get_default_database(default="test")
        )
        cursor = database["dispatchrequests"].find(
            {"createdAt": {"$gte": coverage_start, "$lt": coverage_end}},
            projection=SOURCE_PROJECTION,
        )
        if hasattr(cursor, "batch_size"):
            cursor = cursor.batch_size(1000)
        records = []
        excluded_synthetic = 0
        excluded_unknown_provenance = 0
        for record in cursor:
            provenance = _record_provenance(record)
            if provenance == "synthetic_or_demo":
                excluded_synthetic += 1
            elif provenance == "unknown":
                excluded_unknown_provenance += 1
            records.append(record)
        invalid_date_query = {"createdAt": {"$not": {"$type": "date"}}}
        invalid_date_cursor = database["dispatchrequests"].find(
            invalid_date_query,
            projection=SOURCE_PROJECTION,
        )
        if hasattr(invalid_date_cursor, "batch_size"):
            invalid_date_cursor = invalid_date_cursor.batch_size(1000)
        invalid_date_counts = {
            "total": 0,
            "synthetic_or_demo_provenance": 0,
            "unknown_provenance": 0,
            "real_provenance": 0,
        }
        for record in invalid_date_cursor:
            invalid_date_counts["total"] += 1
            invalid_date_counts[_record_provenance(record) + "_provenance"] += 1
        return (
            records,
            excluded_synthetic,
            excluded_unknown_provenance,
            invalid_date_counts,
        )
    finally:
        client.close()


def _valid_window(start: datetime, end: datetime) -> None:
    for name, value in (("coverage_start", start), ("coverage_end", end)):
        if value.tzinfo is None or value.minute or value.second or value.microsecond:
            raise ValueError(f"{name} must be timezone-aware and aligned to a UTC hour.")
    if end <= start:
        raise ValueError("coverage_end must be later than coverage_start.")


def _missing_periods(timestamps: pd.DatetimeIndex, counts: pd.Series) -> list[dict[str, str]]:
    missing = timestamps[counts.isna().to_numpy()]
    if len(missing) == 0:
        return []
    periods: list[dict[str, str]] = []
    period_start = previous = missing[0]
    for timestamp in missing[1:]:
        if timestamp - previous != pd.Timedelta(hours=1):
            periods.append({
                "start_utc": period_start.isoformat(),
                "end_utc_exclusive": (previous + pd.Timedelta(hours=1)).isoformat(),
            })
            period_start = timestamp
        previous = timestamp
    periods.append({
        "start_utc": period_start.isoformat(),
        "end_utc_exclusive": (previous + pd.Timedelta(hours=1)).isoformat(),
    })
    return periods


def build_hourly_dataset(
    records: Iterable[dict[str, Any]],
    coverage_start: datetime,
    coverage_end: datetime,
    *,
    complete_coverage_confirmed: bool,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Aggregate observed dispatches; fill empty hours only after coverage attestation."""
    _valid_window(coverage_start, coverage_end)
    start = coverage_start.astimezone(timezone.utc)
    end = coverage_end.astimezone(timezone.utc)
    timestamps = pd.date_range(start=start, end=end, freq="h", inclusive="left")
    counts: Counter[datetime] = Counter()
    ids_by_hour: dict[datetime, list[str]] = {}
    invalid_timestamps = 0
    excluded_synthetic = 0
    excluded_unknown_provenance = 0
    unverified_provenance_buckets: set[datetime] = set()
    for record in records:
        provenance = _record_provenance(record)
        if provenance == "synthetic_or_demo":
            excluded_synthetic += 1
            continue
        created_at = record.get("createdAt")
        if not isinstance(created_at, datetime):
            invalid_timestamps += 1
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        else:
            created_at = created_at.astimezone(timezone.utc)
        if not start <= created_at < end:
            continue
        bucket = created_at.replace(minute=0, second=0, microsecond=0)
        if provenance == "unknown":
            excluded_unknown_provenance += 1
            unverified_provenance_buckets.add(bucket)
            continue
        counts[bucket] += 1
        ids_by_hour.setdefault(bucket, []).append(str(record.get("_id", "")))

    values = []
    source_ids = []
    for timestamp in timestamps.to_pydatetime():
        bucket = timestamp.replace(tzinfo=timezone.utc)
        observed_count = counts.get(bucket)
        if bucket in unverified_provenance_buckets:
            values.append(np.nan)
        elif observed_count is not None:
            values.append(observed_count)
        else:
            values.append(0 if complete_coverage_confirmed else np.nan)
        source_ids.append(json.dumps(ids_by_hour.get(bucket, []), separators=(",", ":")))

    dataset = pd.DataFrame({
        "timestamp": timestamps,
        "request_count": values,
        "source_dispatch_ids": source_ids,
        "data_source": "real",
    })
    train_end = int(len(dataset) * 0.70)
    validation_end = train_end + int(len(dataset) * 0.15)
    dataset["dataset_split"] = (
        ["train"] * train_end
        + ["validation"] * (validation_end - train_end)
        + ["test"] * (len(dataset) - validation_end)
    )

    timestamps_series = pd.to_datetime(dataset["timestamp"], utc=True)
    request_counts = pd.to_numeric(dataset["request_count"], errors="coerce")
    dataset["hour_of_day"] = timestamps_series.dt.hour
    dataset["day_of_week"] = timestamps_series.dt.dayofweek
    dataset["month"] = timestamps_series.dt.month
    dataset["is_weekend"] = (timestamps_series.dt.dayofweek >= 5).astype(int)
    dataset["previous_hour_demand"] = request_counts.shift(1)
    dataset["previous_day_same_hour_demand"] = request_counts.shift(HOURS_PER_DAY)
    dataset["previous_week_same_hour_demand"] = request_counts.shift(HOURS_PER_WEEK)
    dataset["previous_24_hour_average"] = request_counts.shift(1).rolling(
        window=HOURS_PER_DAY,
        min_periods=HOURS_PER_DAY,
    ).mean()

    missing_periods = _missing_periods(timestamps, request_counts)
    report = {
        "source_collection": "dispatchrequests",
        "source_field": "createdAt",
        "coverage_start_utc": start.isoformat(),
        "coverage_end_utc_exclusive": end.isoformat(),
        "coverage_hours": len(timestamps),
        "coverage_attested_complete": complete_coverage_confirmed,
        "observed_dispatches": int(sum(counts.values())),
        "source_records_excluded_as_synthetic_or_demo": excluded_synthetic,
        "source_records_excluded_for_unknown_provenance": excluded_unknown_provenance,
        "observed_hour_buckets": int(len(counts)),
        "missing_hour_buckets": int(request_counts.isna().sum()),
        "missing_periods": missing_periods,
        "invalid_source_timestamps": invalid_timestamps,
        "label_availability": {
            "available_hour_labels": int(request_counts.notna().sum()),
            "missing_hour_labels": int(request_counts.isna().sum()),
        },
        "zero_count_hours_filled": (
            int((request_counts == 0).sum()) if complete_coverage_confirmed else 0
        ),
        "synthetic_rows": 0,
    }
    return dataset, report


def add_readiness_report(dataset: pd.DataFrame, report: dict[str, Any]) -> dict[str, Any]:
    valid_rows = dataset.dropna(subset=["request_count", *FEATURE_COLUMNS])
    split_counts = {
        split: int(
            valid_rows["dataset_split"].eq(split).sum()
        )
        for split in ("train", "validation", "test")
    }
    training_ready = (
        report["coverage_attested_complete"]
        and report["coverage_hours"] >= MINIMUM_COVERAGE_HOURS
        and report["missing_hour_buckets"] == 0
        and report.get("source_documents_with_missing_or_invalid_created_at", 0) == 0
        and split_counts["train"] >= MINIMUM_TRAIN_ROWS
        and split_counts["validation"] >= MINIMUM_VALIDATION_ROWS
        and split_counts["test"] >= MINIMUM_TEST_ROWS
    )
    return {
        **report,
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset_rows": len(dataset),
        "feature_rows_with_complete_labels": len(valid_rows),
        "missing_feature_values": {
            column: int(dataset[column].isna().sum())
            for column in FEATURE_COLUMNS
        },
        "split_counts": split_counts,
        "minimum_coverage_hours_for_readiness": MINIMUM_COVERAGE_HOURS,
        "minimum_split_rows": {
            "train": MINIMUM_TRAIN_ROWS,
            "validation": MINIMUM_VALIDATION_ROWS,
            "test": MINIMUM_TEST_ROWS,
        },
        "split_strategy": (
            "Contiguous chronological 70/15/15 by UTC hour; each lag uses "
            "only strictly earlier observed buckets."
        ),
        "training_ready": training_ready,
        "training_readiness_reason": (
            "Complete coverage, history, and split minimums are satisfied."
            if training_ready
            else (
                "Documents with missing or invalid createdAt values prevent readiness."
                if report.get("source_documents_with_missing_or_invalid_created_at", 0) > 0
                else "Coverage or label/split minimums are not satisfied; do not train."
            )
        ),
        "feature_columns": FEATURE_COLUMNS,
        "provenance_columns_excluded_from_features": [
            "timestamp",
            "request_count",
            "source_dispatch_ids",
            "data_source",
            "dataset_split",
        ],
    }


def _git_revision() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _working_tree_dirty() -> bool:
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--", "ml/demand_forecasting"],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(result.stdout.strip())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_real_outputs(
    dataset: pd.DataFrame,
    report: dict[str, Any],
    output_dir: Path = REAL_OUTPUT_DIR,
) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "demand_forecasting_dataset.csv"
    report_path = output_dir / "data_quality_report.json"
    manifest_path = output_dir / "manifest.json"
    export_report = add_readiness_report(dataset, report)
    dataset.to_csv(csv_path, index=False, na_rep="")
    report_path.write_text(
        json.dumps(export_report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    manifest = {
        "dataset": "demand_forecasting",
        "source_collections": ["dispatchrequests"],
        "source_field": "createdAt",
        "exported_at_utc": export_report["exported_at_utc"],
        "code_revision": _git_revision(),
        "working_tree_dirty": _working_tree_dirty(),
        "synthetic_rows": 0,
        "csv_sha256": _sha256_file(csv_path),
        "quality_report_sha256": _sha256_file(report_path),
        "feature_columns": FEATURE_COLUMNS,
        "target_column": "request_count",
        "coverage_start_utc": export_report["coverage_start_utc"],
        "coverage_end_utc_exclusive": export_report["coverage_end_utc_exclusive"],
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return csv_path, report_path, manifest_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export read-only real dispatch demand history."
    )
    parser.add_argument("--coverage-start", required=True, help="Verified UTC coverage start.")
    parser.add_argument("--coverage-end", required=True, help="Exclusive verified UTC coverage end.")
    parser.add_argument(
        "--confirm-complete-coverage",
        action="store_true",
        help="Attest that dispatch creation data is complete for the requested interval.",
    )
    arguments = parser.parse_args()
    coverage_start = parse_utc_hour(arguments.coverage_start, "--coverage-start")
    coverage_end = parse_utc_hour(arguments.coverage_end, "--coverage-end")
    mongo_uri, database_name = get_connection_settings()
    try:
        (
            records,
            excluded_synthetic,
            excluded_unknown_provenance,
            invalid_created_at_counts,
        ) = fetch_dispatch_creation_records(
            mongo_uri, database_name, coverage_start, coverage_end
        )
    except Exception:
        raise RuntimeError(
            "Could not read the SWERV dispatch collection; check read-only MongoDB configuration."
        ) from None
    dataset, report = build_hourly_dataset(
        records,
        coverage_start,
        coverage_end,
        complete_coverage_confirmed=arguments.confirm_complete_coverage,
    )
    report["source_records_excluded_as_synthetic_or_demo"] = excluded_synthetic
    report["source_records_excluded_for_unknown_provenance"] = excluded_unknown_provenance
    report["source_documents_with_missing_or_invalid_created_at"] = (
        invalid_created_at_counts["total"]
    )
    report["invalid_created_at_documents_by_provenance"] = {
        "real_provenance": invalid_created_at_counts["real_provenance"],
        "synthetic_or_demo_provenance": invalid_created_at_counts[
            "synthetic_or_demo_provenance"
        ],
        "unknown_provenance": invalid_created_at_counts["unknown_provenance"],
    }
    csv_path, report_path, manifest_path = write_real_outputs(dataset, report)
    print(json.dumps({
        **add_readiness_report(dataset, report),
        "dataset_files_written": True,
        "csv_path": str(csv_path),
        "report_path": str(report_path),
        "manifest_path": str(manifest_path),
    }, indent=2))


if __name__ == "__main__":
    main()
