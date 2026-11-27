"""Evaluate privacy-safe ETA features on all valid LaDe-D Jilin deliveries."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from src import lade_research


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WORKSPACE_ROOT.parents[1]
RAW_FILE_PATH = lade_research.RAW_FILE_PATH
OUTPUT_DIRECTORY = WORKSPACE_ROOT / "data" / "real" / "lade_d_all_valid_v3"
DATASET_FILE_NAME = "lade_jilin_all_valid_dataset_v3.csv"
QUALITY_FILE_NAME = "data_quality_report_v3.json"
EVALUATION_FILE_NAME = "rolling_evaluation_report_v3.json"
MANIFEST_FILE_NAME = "source_manifest_v3.json"
TARGET_COLUMN = lade_research.TARGET_COLUMN
TIMEZONE = ZoneInfo("Asia/Shanghai")
MINIMUM_TIME_BIN_ROWS = 30

FEATURE_COLUMNS = [
    "accept_hour_cst",
    "accept_minute_of_day",
    "accept_time_sin",
    "accept_time_cos",
    "accept_weekday_sin",
    "accept_weekday_cos",
    "accept_month_sin",
    "accept_month_cos",
]

ROLLING_FOLDS = [
    {"name": "june_2022", "train_end": "2022-05-31", "validation_month": 6},
    {"name": "july_2022", "train_end": "2022-06-30", "validation_month": 7},
    {"name": "august_2022", "train_end": "2022-07-31", "validation_month": 8},
]
FINAL_TRAIN_END = "2022-08-31"
FINAL_TEST_START = "2022-09-01"
MODEL_NAMES = ("gradient_boosting_absolute_error", "random_forest_absolute_error")
EXCLUDED_SOURCE_FIELDS = [
    "aoi_id",
    "order_id",
    "courier_id",
    "region_id",
    "lng",
    "lat",
    "accept_gps_time",
    "accept_gps_lng",
    "accept_gps_lat",
    "delivery_time",
    "delivery_gps_time",
    "delivery_gps_lng",
    "delivery_gps_lat",
    "ds",
    "aoi_type",
]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def add_acceptance_features(dataset: pd.DataFrame) -> pd.DataFrame:
    """Derive features solely from the acceptance timestamp."""
    result = dataset.copy()
    accepted = pd.to_datetime(result["accept_time_utc"], utc=True).dt.tz_convert(TIMEZONE)
    minute_of_day = accepted.dt.hour * 60 + accepted.dt.minute
    result["accept_hour_cst"] = accepted.dt.hour.astype(int)
    result["accept_minute_of_day"] = minute_of_day.astype(int)
    result["accept_time_sin"] = np.sin(2 * np.pi * minute_of_day / 1440)
    result["accept_time_cos"] = np.cos(2 * np.pi * minute_of_day / 1440)
    weekday = accepted.dt.dayofweek
    result["accept_weekday_sin"] = np.sin(2 * np.pi * weekday / 7)
    result["accept_weekday_cos"] = np.cos(2 * np.pi * weekday / 7)
    month = accepted.dt.month
    result["accept_month_sin"] = np.sin(2 * np.pi * (month - 1) / 12)
    result["accept_month_cos"] = np.cos(2 * np.pi * (month - 1) / 12)
    return result


def _acceptance_dates(dataset: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(dataset["accept_time_utc"], utc=True).dt.tz_convert(TIMEZONE).dt.date


def _calendar_partition(
    dataset: pd.DataFrame,
    start_date: str | None,
    end_date: str,
) -> pd.DataFrame:
    dates = _acceptance_dates(dataset)
    selected = dates <= pd.Timestamp(end_date).date()
    if start_date is not None:
        selected &= dates >= pd.Timestamp(start_date).date()
    return dataset.loc[selected].copy()


def _time_block_partition(dataset: pd.DataFrame, month: int) -> pd.DataFrame:
    accepted = pd.to_datetime(dataset["accept_time_utc"], utc=True).dt.tz_convert(TIMEZONE)
    return dataset.loc[accepted.dt.month == month].copy()


def _assert_disjoint_timestamps(*partitions: pd.DataFrame) -> None:
    timestamp_sets = [
        set(partition["accept_time_utc"].astype(str))
        for partition in partitions
    ]
    for index, timestamps in enumerate(timestamp_sets):
        if any(timestamps.intersection(other) for other in timestamp_sets[index + 1:]):
            raise ValueError("Identical acceptance timestamps cross evaluation partitions.")


def _metric_values(actual: pd.Series, predicted: np.ndarray) -> dict[str, float]:
    return {
        "mae_minutes": float(mean_absolute_error(actual, predicted)),
        "rmse_minutes": float(np.sqrt(mean_squared_error(actual, predicted))),
        "r2": float(r2_score(actual, predicted)),
    }


def _global_median_predictions(train: pd.DataFrame, evaluation: pd.DataFrame) -> np.ndarray:
    median = float(train[TARGET_COLUMN].median())
    return np.full(len(evaluation), median, dtype=float)


def _time_of_day_median_predictions(
    train: pd.DataFrame,
    evaluation: pd.DataFrame,
) -> tuple[np.ndarray, dict[str, float]]:
    """Use training-only hourly medians, backing off to the training global median."""
    global_median = float(train[TARGET_COLUMN].median())
    hourly_counts = train.groupby("accept_hour_cst")[TARGET_COLUMN].size()
    hourly_medians = train.groupby("accept_hour_cst")[TARGET_COLUMN].median()
    usable_hours = hourly_counts[hourly_counts >= MINIMUM_TIME_BIN_ROWS].index
    medians = {
        int(hour): float(hourly_medians.loc[hour])
        for hour in usable_hours
    }
    predictions = np.asarray([
        medians.get(int(hour), global_median)
        for hour in evaluation["accept_hour_cst"]
    ], dtype=float)
    return predictions, {
        "training_global_fallback_median_minutes": global_median,
        "hourly_bins_learned": len(medians),
        "minimum_training_rows_per_hour": MINIMUM_TIME_BIN_ROWS,
    }


def _model_factories() -> dict[str, Any]:
    return {
        "gradient_boosting_absolute_error": lambda: GradientBoostingRegressor(
            loss="absolute_error",
            n_estimators=100,
            learning_rate=0.05,
            max_depth=2,
            min_samples_leaf=20,
            random_state=42,
        ),
        "random_forest_absolute_error": lambda: RandomForestRegressor(
            criterion="absolute_error",
            n_estimators=100,
            max_depth=14,
            min_samples_leaf=20,
            max_features=1.0,
            random_state=42,
            n_jobs=-1,
        ),
    }


def _fit_and_score(
    training: pd.DataFrame,
    evaluation: pd.DataFrame,
    model_factories: dict[str, Any],
) -> dict[str, Any]:
    train_x = training[FEATURE_COLUMNS].astype(float)
    train_y = training[TARGET_COLUMN].astype(float)
    evaluation_x = evaluation[FEATURE_COLUMNS].astype(float)
    evaluation_y = evaluation[TARGET_COLUMN].astype(float)
    scores: dict[str, Any] = {
        "global_median_baseline": _metric_values(
            evaluation_y,
            _global_median_predictions(training, evaluation),
        )
    }
    tod_predictions, tod_details = _time_of_day_median_predictions(training, evaluation)
    scores["time_of_day_median_baseline"] = {
        **_metric_values(evaluation_y, tod_predictions),
        **tod_details,
    }
    fitted_models = {}
    for name, factory in model_factories.items():
        model = factory()
        model.fit(train_x, train_y)
        predictions = model.predict(evaluation_x)
        scores[name] = _metric_values(evaluation_y, predictions)
        fitted_models[name] = (model, predictions)
    return {"metrics": scores, "fitted_models": fitted_models}


def _time_coverage(dataset: pd.DataFrame) -> dict[str, str]:
    accepted_utc = pd.to_datetime(dataset["accept_time_utc"], utc=True)
    accepted_local = accepted_utc.dt.tz_convert(TIMEZONE)
    return {
        "accept_start_cst": accepted_local.min().isoformat(),
        "accept_end_cst": accepted_local.max().isoformat(),
        "accept_start_utc": accepted_utc.min().isoformat(),
        "accept_end_utc": accepted_utc.max().isoformat(),
    }


def _monthly_metrics(
    dataset: pd.DataFrame,
    predictions: dict[str, np.ndarray],
) -> dict[str, Any]:
    months = pd.to_datetime(dataset["accept_time_utc"], utc=True).dt.tz_convert(TIMEZONE).dt.month
    report: dict[str, Any] = {}
    actual = dataset[TARGET_COLUMN].astype(float)
    for month in sorted(months.unique()):
        mask = (months == month).to_numpy()
        report[str(int(month))] = {
            "sample_count": int(mask.sum()),
            **{
                model_name: _metric_values(actual.loc[mask], prediction[mask])
                for model_name, prediction in predictions.items()
            },
        }
    return report


def _acceptance_hour_metrics(
    dataset: pd.DataFrame,
    predictions: dict[str, np.ndarray],
) -> dict[str, Any]:
    report: dict[str, Any] = {}
    actual = dataset[TARGET_COLUMN].astype(float).reset_index(drop=True)
    hours = dataset["accept_hour_cst"].reset_index(drop=True)
    for hour in sorted(hours.unique()):
        mask = (hours == hour).to_numpy()
        report[str(int(hour))] = {
            "sample_count": int(mask.sum()),
            **{
                model_name: {
                    "mae_minutes": float(mean_absolute_error(
                        actual.loc[mask],
                        prediction[mask],
                    ))
                }
                for model_name, prediction in predictions.items()
            },
        }
    return report


def evaluate_all_valid(dataset: pd.DataFrame) -> dict[str, Any]:
    """Run expanding monthly validation and one later-month holdout."""
    required = {"accept_time_utc", TARGET_COLUMN, "accept_hour_cst"}
    missing = sorted(required - set(dataset.columns))
    if missing:
        raise ValueError(f"Dataset is missing required evaluation columns: {', '.join(missing)}")
    if dataset.empty:
        raise ValueError("Cannot evaluate an empty dataset.")
    model_factories = _model_factories()
    fold_reports: list[dict[str, Any]] = []
    fold_model_metrics: dict[str, list[dict[str, float]]] = {
        name: [] for name in model_factories
    }
    for fold in ROLLING_FOLDS:
        training = _calendar_partition(dataset, None, fold["train_end"])
        validation = _time_block_partition(dataset, fold["validation_month"])
        _assert_disjoint_timestamps(training, validation)
        if training.empty or validation.empty:
            raise ValueError(f"Rolling fold {fold['name']} has an empty partition.")
        outcome = _fit_and_score(training, validation, model_factories)
        metrics = outcome["metrics"]
        for model_name in model_factories:
            fold_model_metrics[model_name].append(metrics[model_name])
        fold_reports.append({
            "name": fold["name"],
            "training_rows": len(training),
            "validation_rows": len(validation),
            "training_time_coverage": _time_coverage(training),
            "validation_time_coverage": _time_coverage(validation),
            "metrics": metrics,
        })

    final_training = _calendar_partition(dataset, None, FINAL_TRAIN_END)
    final_test = _calendar_partition(dataset, FINAL_TEST_START, "2022-10-31")
    _assert_disjoint_timestamps(final_training, final_test)
    if final_training.empty or final_test.empty:
        raise ValueError("Final chronological train/test partition is empty.")
    final_outcome = _fit_and_score(final_training, final_test, model_factories)
    test_metrics = final_outcome["metrics"]
    test_predictions = {
        "global_median_baseline": _global_median_predictions(final_training, final_test),
        "time_of_day_median_baseline": _time_of_day_median_predictions(
            final_training, final_test
        )[0],
        **{
            name: result[1]
            for name, result in final_outcome["fitted_models"].items()
        },
    }
    model_consistency = {}
    for model_name in model_factories:
        rolling_values = fold_model_metrics[model_name]
        model_consistency[model_name] = {
            "rolling_folds_beating_global_median": sum(
                item[model_name]["mae_minutes"] < item["global_median_baseline"]["mae_minutes"]
                for item in (report["metrics"] for report in fold_reports)
            ),
            "rolling_folds_beating_time_of_day_median": sum(
                item[model_name]["mae_minutes"] < item["time_of_day_median_baseline"]["mae_minutes"]
                for item in (report["metrics"] for report in fold_reports)
            ),
            "rolling_fold_count": len(rolling_values),
            "final_test_beats_global_median": (
                test_metrics[model_name]["mae_minutes"]
                < test_metrics["global_median_baseline"]["mae_minutes"]
            ),
            "final_test_beats_time_of_day_median": (
                test_metrics[model_name]["mae_minutes"]
                < test_metrics["time_of_day_median_baseline"]["mae_minutes"]
            ),
        }
        model_consistency[model_name]["consistent_improvement"] = (
            model_consistency[model_name]["rolling_folds_beating_global_median"]
            == len(rolling_values)
            and model_consistency[model_name]["rolling_folds_beating_time_of_day_median"]
            == len(rolling_values)
            and model_consistency[model_name]["final_test_beats_global_median"]
            and model_consistency[model_name]["final_test_beats_time_of_day_median"]
        )

    return {
        "status": (
            "consistent_improvement_observed"
            if any(item["consistent_improvement"] for item in model_consistency.values())
            else "no_consistent_improvement"
        ),
        "features": FEATURE_COLUMNS,
        "excluded_source_features": EXCLUDED_SOURCE_FIELDS,
        "aoi_type_decision": (
            "excluded: documentation identifies it as an AOI category but does not "
            "establish that it is available at prediction time"
        ),
        "region_id_decision": "excluded: no explicit privacy approval",
        "target": TARGET_COLUMN,
        "target_definition": "delivery_time minus accept_time, in minutes",
        "scikit_learn_version": __import__("sklearn").__version__,
        "model_objectives": {
            "gradient_boosting_absolute_error": "GradientBoostingRegressor(loss='absolute_error')",
            "random_forest_absolute_error": "RandomForestRegressor(criterion='absolute_error')",
        },
        "rolling_validation": {
            "strategy": "expanding monthly train windows; each later month is a validation block",
            "folds": fold_reports,
        },
        "final_test": {
            "training_rows": len(final_training),
            "test_rows": len(final_test),
            "training_end_cst": FINAL_TRAIN_END,
            "test_start_cst": FINAL_TEST_START,
            "training_time_coverage": _time_coverage(final_training),
            "test_time_coverage": _time_coverage(final_test),
            "metrics": test_metrics,
            "monthly_metrics": _monthly_metrics(final_test, test_predictions),
            "acceptance_hour_metrics": _acceptance_hour_metrics(final_test, test_predictions),
        },
        "model_consistency": model_consistency,
        "artifact_policy": "no model artifacts saved",
        "validation_and_test_targets_used_to_construct_baselines": False,
    }


def _quality_report(
    source: pd.DataFrame,
    prepared: pd.DataFrame,
    preparation_report: dict[str, Any],
) -> dict[str, Any]:
    month = pd.to_datetime(
        prepared["accept_time_utc"], utc=True
    ).dt.tz_convert(TIMEZONE).dt.month
    report = {
        **preparation_report,
        "requested_record_count": "all valid unique source records",
        "prepared_record_count": len(prepared),
        "duration_quantiles_minutes": {
            str(q): float(prepared[TARGET_COLUMN].quantile(q))
            for q in (0, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99, 1)
        },
        "missing_values": {
            column: int(prepared[column].isna().sum())
            for column in prepared.columns
        },
        "monthly_record_counts_cst": {
            str(int(key)): int(value)
            for key, value in month.value_counts().sort_index().items()
        },
        "source_rows_read": len(source),
        "source_records_duplicated_or_synthetic": 0,
        "coordinates_or_gps_exported": False,
        "personal_or_package_courier_identifiers_exported": False,
        "region_id_or_aoi_id_exported": False,
        "synthetic_rows": 0,
    }
    report.pop("target_records_available", None)
    report.pop("records_after_selection", None)
    report["feature_columns"] = FEATURE_COLUMNS
    report["non_feature_columns"] = [
        "accept_time_utc",
        "delivery_time_utc",
        TARGET_COLUMN,
        "source_dataset",
        "source_city",
        "source_split",
        "source_row_number",
    ]
    report["raw_ids_and_locations_exported"] = False
    return report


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


def run_research() -> dict[str, Any]:
    """Evaluate the existing local shard and write a new, non-overwriting v2 bundle."""
    if OUTPUT_DIRECTORY.exists():
        raise FileExistsError(
            f"Research output directory already exists; refusing to overwrite: {OUTPUT_DIRECTORY}"
        )
    if not RAW_FILE_PATH.is_file():
        raise FileNotFoundError(f"Expected local LaDe-D shard is unavailable: {RAW_FILE_PATH}")

    raw_hash = _sha256_file(RAW_FILE_PATH)
    if raw_hash != lade_research.SOURCE_SHA256:
        raise ValueError("Local LaDe-D shard does not match the pinned source SHA-256.")
    source = pd.read_parquet(RAW_FILE_PATH, engine="pyarrow")
    prepared, preparation_report = lade_research.prepare_records(
        source,
        target_records=len(source),
    )
    if prepared.empty or len(prepared) != preparation_report["valid_unique_records_after_cleaning"]:
        raise RuntimeError("Prepared rows do not match the valid unique source-row count.")
    prepared = add_acceptance_features(prepared)
    prepared = prepared.loc[
        :,
        [
            "accept_time_utc",
            "delivery_time_utc",
            *FEATURE_COLUMNS,
            TARGET_COLUMN,
            "source_dataset",
            "source_city",
            "source_split",
            "source_row_number",
        ],
    ]
    quality = _quality_report(source, prepared, preparation_report)
    evaluation = evaluate_all_valid(prepared)

    dataset_path = OUTPUT_DIRECTORY / DATASET_FILE_NAME
    quality_path = OUTPUT_DIRECTORY / QUALITY_FILE_NAME
    evaluation_path = OUTPUT_DIRECTORY / EVALUATION_FILE_NAME
    manifest_path = OUTPUT_DIRECTORY / MANIFEST_FILE_NAME
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=False)
    prepared.to_csv(dataset_path, index=False)
    _write_json(quality_path, quality)
    _write_json(evaluation_path, evaluation)
    manifest = {
        "dataset": lade_research.SOURCE_DATASET,
        "source_city": lade_research.SOURCE_CITY,
        "source_split": "delivery_jl",
        "source_revision": "e1f85a3339848b9eb606ce543fcaaba3f4be1893",
        "source_url": lade_research.SOURCE_URL,
        "source_file": RAW_FILE_PATH.name,
        "source_file_size_bytes": RAW_FILE_PATH.stat().st_size,
        "source_file_sha256": raw_hash,
        "source_xet_hash": lade_research.SOURCE_XET_HASH,
        "source_timezone": "Asia/Shanghai (UTC+08:00)",
        "source_rows_read": len(source),
        "valid_unique_records": len(prepared),
        "synthetic_rows": 0,
        "dataset_csv": dataset_path.name,
        "dataset_csv_sha256": _sha256_file(dataset_path),
        "quality_report": quality_path.name,
        "quality_report_sha256": _sha256_file(quality_path),
        "evaluation_report": evaluation_path.name,
        "evaluation_report_sha256": _sha256_file(evaluation_path),
        "code_revision": _git_revision(),
        "preparation_script_sha256": _sha256_file(Path(lade_research.__file__)),
        "evaluation_script_sha256": _sha256_file(Path(__file__)),
        "exported_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
        "dataset_role": "external LaDe-D research data; not SWERV operational data",
        "license_metadata": "Apache-2.0; dataset documentation describes research-purpose use",
        "no_database_access": True,
        "no_model_artifacts_saved": True,
    }
    _write_json(manifest_path, manifest)
    return {
        "output_directory": str(OUTPUT_DIRECTORY),
        "download_size_bytes": RAW_FILE_PATH.stat().st_size,
        "quality_report": quality,
        "evaluation_report": evaluation,
        "source_manifest": manifest,
    }


if __name__ == "__main__":
    print(json.dumps(run_research(), indent=2))
