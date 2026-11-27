"""Prepare and locally evaluate a small LaDe-D delivery research dataset."""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.dummy import DummyRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WORKSPACE_ROOT.parents[1]
RAW_DIRECTORY = WORKSPACE_ROOT / "data" / "raw" / "lade_d"
RAW_FILE_NAME = "delivery_jl-00000-of-00001-a4fbefe3c368583c.parquet"
RAW_FILE_PATH = RAW_DIRECTORY / RAW_FILE_NAME
OUTPUT_DIRECTORY = WORKSPACE_ROOT / "data" / "real" / "lade_d"
SOURCE_URL = (
    "https://huggingface.co/datasets/Cainiao-AI/LaDe-D/resolve/"
    "e1f85a3339848b9eb606ce543fcaaba3f4be1893/data/"
    "delivery_jl-00000-of-00001-a4fbefe3c368583c.parquet"
)
SOURCE_SHA256 = "ed0296b83d84f739bb91ab3d3cf1a430cf71e3793e25ddf50f88aa3ef34b51fc"
SOURCE_XET_HASH = "11a963726a31cd7906b9937ce38c5c902097c3306958acdbbb0a46ee1b43c357"
SOURCE_DATASET = "Cainiao-AI/LaDe-D"
SOURCE_CITY = "Jilin"
SOURCE_YEAR = 2022
SOURCE_TIMEZONE = ZoneInfo("Asia/Shanghai")
TARGET_RECORDS = 10_000
TARGET_COLUMN = "delivery_duration_minutes"
FEATURE_COLUMNS = [
    "accept_hour_cst",
    "accept_day_of_week_cst",
    "accept_month_cst",
]
REQUIRED_COLUMNS = {"order_id", "accept_time", "delivery_time", "ds"}
OUTPUT_COLUMNS = [
    "accept_time_utc",
    "delivery_time_utc",
    *FEATURE_COLUMNS,
    TARGET_COLUMN,
    "source_dataset",
    "source_city",
    "source_split",
    "source_row_number",
]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_source(path: Path = RAW_FILE_PATH) -> Path:
    """Download only the pinned Jilin LaDe-D parcel-delivery shard."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if sha256_file(path) != SOURCE_SHA256:
            raise ValueError(f"Existing LaDe-D source file has an unexpected hash: {path}")
        return path

    temporary_path = path.with_suffix(path.suffix + ".download")
    try:
        urllib.request.urlretrieve(SOURCE_URL, temporary_path)
        if sha256_file(temporary_path) != SOURCE_SHA256:
            raise ValueError("Downloaded LaDe-D source file failed its SHA-256 check.")
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return path


def parse_source_datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is missing or not text")
    parsed = datetime.strptime(value.strip(), "%m-%d %H:%M:%S")
    return parsed.replace(year=SOURCE_YEAR, tzinfo=SOURCE_TIMEZONE)


def parse_delivery_date(value: Any) -> datetime.date:
    try:
        day_code = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("ds is missing or invalid") from error
    if day_code < 101 or day_code > 1231:
        raise ValueError("ds is outside the expected MMDD format")
    try:
        return datetime.strptime(f"{SOURCE_YEAR}{day_code:04d}", "%Y%m%d").date()
    except ValueError as error:
        raise ValueError("ds is not a valid calendar date") from error


def prepare_records(
    source: pd.DataFrame,
    target_records: int = TARGET_RECORDS,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Validate source rows and select at most the requested unique deliveries."""
    missing_columns = sorted(REQUIRED_COLUMNS - set(source.columns))
    if missing_columns:
        raise ValueError(f"LaDe-D source is missing required columns: {', '.join(missing_columns)}")

    source = source.copy().reset_index(drop=True)
    source["source_row_number"] = np.arange(1, len(source) + 1)
    duplicate_ids = source["order_id"].notna() & source["order_id"].duplicated(keep=False)
    duplicate_rows = int(duplicate_ids.sum())
    counts: Counter[str] = Counter()
    records: list[dict[str, Any]] = []

    for row in source.loc[~duplicate_ids].to_dict(orient="records"):
        if pd.isna(row["order_id"]):
            counts["missing_package_id"] += 1
            continue
        try:
            accept_at = parse_source_datetime(row["accept_time"])
        except (TypeError, ValueError):
            counts["missing_or_invalid_accept_time"] += 1
            continue
        try:
            deliver_at = parse_source_datetime(row["delivery_time"])
        except (TypeError, ValueError):
            counts["missing_or_invalid_delivery_time"] += 1
            continue
        try:
            delivery_date = parse_delivery_date(row["ds"])
        except ValueError:
            counts["missing_or_invalid_delivery_date"] += 1
            continue
        if not datetime(2022, 5, 1).date() <= delivery_date <= datetime(2022, 10, 31).date():
            counts["delivery_date_outside_documented_source_coverage"] += 1
            continue
        if not datetime(2022, 5, 1).date() <= accept_at.date() <= datetime(2022, 10, 31).date():
            counts["accept_time_outside_documented_source_coverage"] += 1
            continue
        if deliver_at.date() != delivery_date:
            counts["delivery_time_ds_date_mismatch"] += 1
            continue
        if accept_at.date() > delivery_date:
            counts["accept_time_after_delivery_date"] += 1
            continue
        duration_minutes = (deliver_at - accept_at).total_seconds() / 60
        if not np.isfinite(duration_minutes) or duration_minutes <= 0:
            counts["non_positive_or_invalid_duration"] += 1
            continue

        accept_utc = accept_at.astimezone(ZoneInfo("UTC"))
        deliver_utc = deliver_at.astimezone(ZoneInfo("UTC"))
        records.append({
            "accept_time_utc": accept_utc.isoformat(),
            "delivery_time_utc": deliver_utc.isoformat(),
            "accept_hour_cst": accept_at.hour,
            "accept_day_of_week_cst": accept_at.weekday(),
            "accept_month_cst": accept_at.month,
            TARGET_COLUMN: duration_minutes,
            "source_dataset": SOURCE_DATASET,
            "source_city": SOURCE_CITY,
            "source_split": "delivery_jl",
            "source_row_number": int(row["source_row_number"]),
        })

    cleaned = pd.DataFrame(records, columns=OUTPUT_COLUMNS)
    if not cleaned.empty:
        cleaned.sort_values(
            ["accept_time_utc", "source_row_number"],
            kind="stable",
            inplace=True,
        )
        cleaned.reset_index(drop=True, inplace=True)
    valid_count = len(cleaned)
    selected = cleaned.iloc[:target_records].copy()
    report = {
        "source_dataset": SOURCE_DATASET,
        "source_city": SOURCE_CITY,
        "source_split": "delivery_jl",
        "source_rows_read": int(len(source)),
        "duplicate_package_id_rows_excluded": duplicate_rows,
        "invalid_rows_excluded_by_reason": dict(sorted(counts.items())),
        "invalid_rows_excluded": int(sum(counts.values()) + duplicate_rows),
        "valid_unique_records_after_cleaning": valid_count,
        "requested_record_count": target_records,
        "prepared_record_count": int(len(selected)),
        "target_records_available": valid_count >= target_records,
        "records_after_selection": int(len(selected)),
        "missing_values": {
            column: int(selected[column].isna().sum())
            for column in OUTPUT_COLUMNS
        },
        "duration_minutes": (
            {
                "minimum": float(selected[TARGET_COLUMN].min()),
                "median": float(selected[TARGET_COLUMN].median()),
                "maximum": float(selected[TARGET_COLUMN].max()),
            }
            if not selected.empty
            else None
        ),
        "time_coverage_utc": (
            {
                "accept_start": selected["accept_time_utc"].min(),
                "accept_end": selected["accept_time_utc"].max(),
                "delivery_start": selected["delivery_time_utc"].min(),
                "delivery_end": selected["delivery_time_utc"].max(),
            }
            if not selected.empty
            else None
        ),
        "feature_columns": FEATURE_COLUMNS,
        "target_column": TARGET_COLUMN,
        "non_feature_columns": [
            "accept_time_utc",
            "delivery_time_utc",
            "source_dataset",
            "source_city",
            "source_split",
            "source_row_number",
            "dataset_split",
        ],
        "raw_ids_and_locations_exported": False,
        "source_timezone": "Asia/Shanghai (UTC+08:00)",
        "timestamp_basis": "accept_time and delivery_time; source local timestamps",
        "dataset_role": "external research data; not SWERV operational data",
        "synthetic_rows": 0,
    }
    return selected, report


def split_chronologically(
    dataset: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Assign whole equal acceptance timestamps to contiguous 70/15/15 splits."""
    ordered = dataset.sort_values("accept_time_utc", kind="stable").reset_index(drop=True)
    groups = ordered.groupby("accept_time_utc", sort=True).size()
    if len(groups) < 3:
        raise ValueError("At least three distinct acceptance timestamps are required.")
    cumulative = groups.cumsum().to_list()
    row_count = len(ordered)
    train_boundary = min(
        range(1, len(groups) - 1),
        key=lambda index: abs(cumulative[index - 1] - row_count * 0.70),
    )
    validation_boundary = min(
        range(train_boundary + 1, len(groups)),
        key=lambda index: abs(cumulative[index - 1] - row_count * 0.85),
    )
    train_timestamps = set(groups.index[:train_boundary])
    validation_timestamps = set(groups.index[train_boundary:validation_boundary])
    train = ordered[ordered["accept_time_utc"].isin(train_timestamps)].copy()
    validation = ordered[ordered["accept_time_utc"].isin(validation_timestamps)].copy()
    test = ordered[
        ~ordered["accept_time_utc"].isin(train_timestamps | validation_timestamps)
    ].copy()
    return train.reset_index(drop=True), validation.reset_index(drop=True), test.reset_index(drop=True)


def _regression_metrics(actual: pd.Series, predicted: np.ndarray) -> dict[str, float]:
    return {
        "mae_minutes": float(mean_absolute_error(actual, predicted)),
        "rmse_minutes": float(np.sqrt(mean_squared_error(actual, predicted))),
        "r2": float(r2_score(actual, predicted)),
    }


def evaluate_models(dataset: pd.DataFrame) -> dict[str, Any]:
    """Compare acceptance-only models to a train-median baseline."""
    train, validation, test = split_chronologically(dataset)
    features_by_split = {
        name: split[FEATURE_COLUMNS].astype(float)
        for name, split in (("train", train), ("validation", validation), ("test", test))
    }
    targets_by_split = {
        name: split[TARGET_COLUMN].astype(float)
        for name, split in (("train", train), ("validation", validation), ("test", test))
    }
    baseline = DummyRegressor(strategy="median")
    baseline.fit(features_by_split["train"], targets_by_split["train"])
    baseline_validation = _regression_metrics(
        targets_by_split["validation"],
        baseline.predict(features_by_split["validation"]),
    )

    factories = {
        "random_forest": lambda: RandomForestRegressor(
            n_estimators=120,
            min_samples_leaf=5,
            max_features=1.0,
            random_state=42,
            n_jobs=-1,
        ),
        "gradient_boosting": lambda: GradientBoostingRegressor(
            n_estimators=100,
            max_depth=2,
            min_samples_leaf=5,
            random_state=42,
        ),
    }
    validation_metrics = {"median_baseline": baseline_validation}
    for name, factory in factories.items():
        candidate = factory()
        candidate.fit(features_by_split["train"], targets_by_split["train"])
        validation_metrics[name] = _regression_metrics(
            targets_by_split["validation"],
            candidate.predict(features_by_split["validation"]),
        )
    selected_name = min(
        validation_metrics,
        key=lambda name: validation_metrics[name]["mae_minutes"],
    )

    final_training_features = pd.concat(
        [features_by_split["train"], features_by_split["validation"]],
        ignore_index=True,
    )
    final_training_target = pd.concat(
        [targets_by_split["train"], targets_by_split["validation"]],
        ignore_index=True,
    )
    final_baseline = DummyRegressor(strategy="median")
    final_baseline.fit(final_training_features, final_training_target)
    if selected_name == "median_baseline":
        selected_model = final_baseline
    else:
        selected_model = factories[selected_name]()
        selected_model.fit(final_training_features, final_training_target)
    test_model_metrics = _regression_metrics(
        targets_by_split["test"],
        selected_model.predict(features_by_split["test"]),
    )
    test_baseline_metrics = _regression_metrics(
        targets_by_split["test"],
        final_baseline.predict(features_by_split["test"]),
    )
    return {
        "status": (
            "model_beats_baseline"
            if test_model_metrics["mae_minutes"] < test_baseline_metrics["mae_minutes"]
            else "model_does_not_beat_baseline"
        ),
        "selected_model": selected_name,
        "features": FEATURE_COLUMNS,
        "target": TARGET_COLUMN,
        "split_sizes": {
            "train": len(train),
            "validation": len(validation),
            "test": len(test),
        },
        "split_time_coverage": {
            name: {
                "start_utc": split["accept_time_utc"].min(),
                "end_utc": split["accept_time_utc"].max(),
            }
            for name, split in (("train", train), ("validation", validation), ("test", test))
        },
        "validation_metrics": {
            "median_baseline": baseline_validation,
            **validation_metrics,
        },
        "test_metrics": {
            "median_baseline": test_baseline_metrics,
            selected_name: test_model_metrics,
        },
        "test_mae_improvement_over_baseline_minutes": (
            test_baseline_metrics["mae_minutes"] - test_model_metrics["mae_minutes"]
        ),
        "training_scope": "local comparison only; no model artifact saved",
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _git_revision() -> str:
    return subprocess.check_output(
        ["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()


def main() -> None:
    source_path = download_source()
    if sha256_file(source_path) != SOURCE_SHA256:
        raise ValueError("LaDe-D source file hash does not match the pinned manifest.")
    source = pd.read_parquet(source_path, engine="pyarrow")
    cleaned, quality_report = prepare_records(source)
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    quality_report_path = OUTPUT_DIRECTORY / "data_quality_report.json"
    if len(cleaned) != TARGET_RECORDS:
        _write_json(quality_report_path, quality_report)
        raise RuntimeError(
            f"Only {len(cleaned)} valid unique LaDe-D records remain; "
            f"{TARGET_RECORDS} are required."
        )

    train, validation, test = split_chronologically(cleaned)
    dataset = cleaned.copy()
    timestamp_to_split: dict[str, str] = {}
    for split_name, split in (
        ("train", train),
        ("validation", validation),
        ("test", test),
    ):
        for timestamp in split["accept_time_utc"].unique():
            timestamp_to_split[timestamp] = split_name
    dataset["dataset_split"] = dataset["accept_time_utc"].map(timestamp_to_split)

    dataset_path = OUTPUT_DIRECTORY / "lade_delivery_time_10k.csv"
    report_path = OUTPUT_DIRECTORY / "training_evaluation_report.json"
    manifest_path = OUTPUT_DIRECTORY / "source_manifest.json"
    dataset.to_csv(dataset_path, index=False)
    metrics = evaluate_models(dataset)
    quality_report.update({
        "split_sizes": metrics["split_sizes"],
        "split_time_coverage": metrics["split_time_coverage"],
        "training_status": metrics["status"],
    })
    _write_json(quality_report_path, quality_report)
    _write_json(report_path, metrics)
    manifest = {
        "dataset": SOURCE_DATASET,
        "source_url": SOURCE_URL,
        "source_city": SOURCE_CITY,
        "source_split": "delivery_jl",
        "source_file": RAW_FILE_NAME,
        "source_file_sha256": sha256_file(source_path),
        "source_xet_hash": SOURCE_XET_HASH,
        "prepared_csv_sha256": sha256_file(dataset_path),
        "quality_report_sha256": sha256_file(quality_report_path),
        "training_report_sha256": sha256_file(report_path),
        "source_revision": "e1f85a3339848b9eb606ce543fcaaba3f4be1893",
        "code_revision": _git_revision(),
        "preparation_script_sha256": sha256_file(Path(__file__)),
        "source_license_metadata": "Apache-2.0",
        "source_usage_note": (
            "LaDe is described by its maintainers as research-purpose data. "
            "This artifact is for local research evaluation only; no deployment."
        ),
        "exported_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
        "source_timezone": "Asia/Shanghai (UTC+08:00)",
        "source_rows_read": len(source),
        "valid_unique_records_after_cleaning": quality_report[
            "valid_unique_records_after_cleaning"
        ],
        "prepared_record_count": len(dataset),
        "source_row_ids_or_courier_ids_exported": False,
        "coordinates_or_gps_exported": False,
        "synthetic_rows": 0,
    }
    _write_json(manifest_path, manifest)
    print(json.dumps({
        "dataset_path": str(dataset_path),
        "quality_report_path": str(quality_report_path),
        "training_report_path": str(report_path),
        "manifest_path": str(manifest_path),
        "download_size_bytes": source_path.stat().st_size,
        "quality_report": quality_report,
        "training_report": metrics,
        "manifest": manifest,
    }, indent=2))


if __name__ == "__main__":
    main()
