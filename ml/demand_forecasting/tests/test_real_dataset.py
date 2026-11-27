"""Mocked safety, coverage, provenance, and split checks for real demand exports."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src import real_dataset


START = datetime(2024, 1, 1, tzinfo=timezone.utc)


def dispatch(
    dispatch_id: str,
    hour: int,
    *,
    source: str | None = "operational",
) -> dict:
    record = {
        "_id": dispatch_id,
        "createdAt": START + timedelta(hours=hour, minutes=20),
    }
    if source is not None:
        record["dataSource"] = source
    return record


class RealDemandDatasetTests(unittest.TestCase):
    def test_parse_utc_hour_requires_timezone_and_hour_alignment(self) -> None:
        self.assertEqual(
            real_dataset.parse_utc_hour("2024-01-01T00:00:00Z", "start"),
            START,
        )
        with self.assertRaises(ValueError):
            real_dataset.parse_utc_hour("2024-01-01T00:00:00", "start")
        with self.assertRaises(ValueError):
            real_dataset.parse_utc_hour("2024-01-01T00:30:00Z", "start")

    def test_unattested_empty_hours_remain_missing_not_zero(self) -> None:
        dataset, report = real_dataset.build_hourly_dataset(
            [dispatch("a", 0), dispatch("b", 2)],
            START,
            START + timedelta(hours=4),
            complete_coverage_confirmed=False,
        )

        self.assertEqual(dataset["request_count"].iloc[0], 1)
        self.assertTrue(dataset["request_count"].iloc[1] != dataset["request_count"].iloc[1])
        self.assertEqual(dataset["request_count"].iloc[2], 1)
        self.assertTrue(dataset["request_count"].iloc[3] != dataset["request_count"].iloc[3])
        self.assertEqual(report["missing_hour_buckets"], 2)
        self.assertEqual(report["zero_count_hours_filled"], 0)
        self.assertEqual(len(report["missing_periods"]), 2)

    def test_attested_coverage_fills_empty_hours_and_keeps_source_ids(self) -> None:
        dataset, report = real_dataset.build_hourly_dataset(
            [dispatch("a", 0), dispatch("b", 2)],
            START,
            START + timedelta(hours=3),
            complete_coverage_confirmed=True,
        )

        self.assertEqual(dataset["request_count"].tolist(), [1, 0, 1])
        self.assertEqual(dataset["source_dispatch_ids"].tolist(), ['["a"]', "[]", '["b"]'])
        self.assertEqual(report["missing_hour_buckets"], 0)
        self.assertEqual(report["zero_count_hours_filled"], 1)
        self.assertEqual(report["synthetic_rows"], 0)

    def test_synthetic_rows_are_excluded_even_when_building_directly(self) -> None:
        dataset, report = real_dataset.build_hourly_dataset(
            [
                dispatch("real", 0),
                dispatch("fake", 1, source="synthetic_demo"),
                dispatch("fixture", 1, source="synthetic_fixture"),
            ],
            START,
            START + timedelta(hours=2),
            complete_coverage_confirmed=True,
        )

        self.assertEqual(dataset["request_count"].tolist(), [1, 0])
        self.assertEqual(report["source_records_excluded_as_synthetic_or_demo"], 2)
        self.assertEqual(report["source_records_excluded_for_unknown_provenance"], 0)

    def test_unknown_provenance_is_excluded_and_bucket_is_not_filled_as_zero(self) -> None:
        dataset, report = real_dataset.build_hourly_dataset(
            [
                dispatch("real", 0),
                dispatch("unmarked", 1, source=None),
                dispatch("unknown", 2, source="imported"),
            ],
            START,
            START + timedelta(hours=3),
            complete_coverage_confirmed=True,
        )

        self.assertEqual(dataset["request_count"].iloc[0], 1)
        self.assertTrue(dataset["request_count"].iloc[1] != dataset["request_count"].iloc[1])
        self.assertTrue(dataset["request_count"].iloc[2] != dataset["request_count"].iloc[2])
        self.assertEqual(report["source_records_excluded_for_unknown_provenance"], 2)
        self.assertEqual(report["missing_hour_buckets"], 2)

    def test_lag_features_use_only_strictly_prior_observations(self) -> None:
        records = [dispatch(f"id-{hour}", hour) for hour in range(170)]
        changed_future = records + [dispatch("extra-future", 169)]
        first, _ = real_dataset.build_hourly_dataset(
            records, START, START + timedelta(hours=170),
            complete_coverage_confirmed=True,
        )
        training_end = first.loc[first["dataset_split"] == "train", "timestamp"].max()
        validation_start = first.loc[first["dataset_split"] == "validation", "timestamp"].min()
        validation_end = first.loc[first["dataset_split"] == "validation", "timestamp"].max()
        test_start = first.loc[first["dataset_split"] == "test", "timestamp"].min()
        self.assertLess(training_end, validation_start)
        self.assertLess(validation_end, test_start)
        second, _ = real_dataset.build_hourly_dataset(
            changed_future, START, START + timedelta(hours=170),
            complete_coverage_confirmed=True,
        )
        row_timestamp = START + timedelta(hours=168)
        first_row = first.loc[first["timestamp"] == row_timestamp].iloc[0]
        second_row = second.loc[second["timestamp"] == row_timestamp].iloc[0]

        for column in real_dataset.FEATURE_COLUMNS:
            self.assertEqual(first_row[column], second_row[column])
        changed_target = second.loc[
            second["timestamp"] == START + timedelta(hours=169),
            "request_count",
        ].iloc[0]
        self.assertEqual(changed_target, 2)

    def test_database_fetch_uses_projection_find_only_and_closes_client(self) -> None:
        class FakeCursor(list):
            def batch_size(self, _size: int):
                return self

        class ReadOnlyCollection:
            def __init__(self, ranged_rows: list[dict], invalid_date_rows: list[dict]):
                self.calls = []
                self.ranged_rows = ranged_rows
                self.invalid_date_rows = invalid_date_rows

            def find(self, query: dict, projection: dict):
                self.calls.append((query, projection))
                rows = (
                    self.invalid_date_rows
                    if "createdAt" in query and "$not" in query["createdAt"]
                    else self.ranged_rows
                )
                return FakeCursor(rows)

        class ReadOnlyDatabase:
            def __init__(self):
                self.collection = ReadOnlyCollection(
                    [
                        dispatch("real", 0),
                        dispatch("synthetic", 1, source="synthetic"),
                        dispatch("unmarked", 1, source=None),
                        dispatch("unknown", 1, source="imported"),
                    ],
                    [
                        {"_id": "missing", "dataSource": "operational"},
                        {"_id": "invalid", "createdAt": "not-a-date"},
                        {"_id": "synthetic-invalid", "isSynthetic": True},
                    ],
                )

            def __getitem__(self, _name: str):
                return self.collection

        class ReadOnlyClient:
            def __init__(self):
                self.database = ReadOnlyDatabase()
                self.closed = False

            def __getitem__(self, _name: str):
                return self.database

            def close(self):
                self.closed = True

        client = ReadOnlyClient()
        with patch.object(real_dataset, "MongoClient", return_value=client):
            records, excluded, unknown, invalid_created_at = (
                real_dataset.fetch_dispatch_creation_records(
                "hidden", "test", START, START + timedelta(hours=2)
                )
            )

        self.assertEqual(
            [row["_id"] for row in records],
            ["real", "synthetic", "unmarked", "unknown"],
        )
        self.assertEqual(excluded, 1)
        self.assertEqual(unknown, 2)
        self.assertEqual(invalid_created_at, {
            "total": 3,
            "synthetic_or_demo_provenance": 1,
            "unknown_provenance": 1,
            "real_provenance": 1,
        })
        self.assertTrue(client.closed)
        self.assertEqual(len(client.database.collection.calls), 2)
        self.assertEqual(
            client.database.collection.calls[0][1],
            real_dataset.SOURCE_PROJECTION,
        )
        self.assertEqual(
            client.database.collection.calls[1][0],
            {"createdAt": {"$not": {"$type": "date"}}},
        )
        self.assertEqual(
            client.database.collection.calls[1][1],
            real_dataset.SOURCE_PROJECTION,
        )
        self.assertNotIn("address", real_dataset.SOURCE_PROJECTION)
        self.assertNotIn("latitude", real_dataset.SOURCE_PROJECTION)

    def test_readiness_report_requires_full_history_and_all_split_minimums(self) -> None:
        short_data, short_report = real_dataset.build_hourly_dataset(
            [dispatch(f"id-{hour}", hour) for hour in range(500)],
            START,
            START + timedelta(hours=500),
            complete_coverage_confirmed=True,
        )
        short_quality = real_dataset.add_readiness_report(short_data, short_report)
        self.assertFalse(short_quality["training_ready"])
        self.assertGreater(short_quality["missing_feature_values"]["previous_week_same_hour_demand"], 0)

        history_hours = real_dataset.MINIMUM_COVERAGE_HOURS
        long_data, long_report = real_dataset.build_hourly_dataset(
            [dispatch(f"id-{hour}", hour) for hour in range(history_hours)],
            START,
            START + timedelta(hours=history_hours),
            complete_coverage_confirmed=True,
        )
        long_quality = real_dataset.add_readiness_report(long_data, long_report)
        self.assertTrue(long_quality["training_ready"])
        self.assertEqual(set(long_quality["split_counts"]), {"train", "validation", "test"})

        long_report["source_documents_with_missing_or_invalid_created_at"] = 1
        invalid_source_quality = real_dataset.add_readiness_report(long_data, long_report)
        self.assertFalse(invalid_source_quality["training_ready"])
        self.assertIn("createdAt", invalid_source_quality["training_readiness_reason"])

    def test_export_writes_csv_report_and_manifest_hashes(self) -> None:
        dataset, report = real_dataset.build_hourly_dataset(
            [dispatch("id-0", 0), dispatch("id-2", 2)],
            START,
            START + timedelta(hours=3),
            complete_coverage_confirmed=False,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            csv_path, report_path, manifest_path = real_dataset.write_real_outputs(
                dataset, report, Path(temporary_directory)
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            quality = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(csv_path.exists())
            self.assertEqual(manifest["synthetic_rows"], 0)
            self.assertEqual(manifest["csv_sha256"], real_dataset._sha256_file(csv_path))
            self.assertEqual(
                manifest["quality_report_sha256"],
                real_dataset._sha256_file(report_path),
            )
            self.assertFalse(quality["training_ready"])
            self.assertEqual(
                quality["provenance_columns_excluded_from_features"],
                [
                    "timestamp",
                    "request_count",
                    "source_dispatch_ids",
                    "data_source",
                    "dataset_split",
                ],
            )


if __name__ == "__main__":
    unittest.main()
