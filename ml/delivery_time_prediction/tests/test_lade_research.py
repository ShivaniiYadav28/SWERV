"""Tests for preparing a privacy-safe LaDe-D delivery research subset."""

from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from src import lade_research


def source_row(
    package_id: int,
    accept_time: str = "09-25 08:08:00",
    delivery_time: str = "09-25 11:32:00",
    ds: int = 925,
) -> dict:
    return {
        "order_id": package_id,
        "courier_id": 100 + package_id,
        "accept_time": accept_time,
        "delivery_time": delivery_time,
        "ds": ds,
        "lat": 43.84,
        "lng": 126.56,
        "accept_gps_lat": 43.84,
        "delivery_gps_lat": 43.85,
    }


class LaDeResearchTests(unittest.TestCase):
    def test_preparation_drops_sensitive_ids_and_location_fields(self) -> None:
        prepared, report = lade_research.prepare_records(
            pd.DataFrame([source_row(index) for index in range(3)]),
            target_records=3,
        )

        self.assertEqual(len(prepared), 3)
        self.assertFalse({"order_id", "courier_id", "lat", "lng", "accept_gps_lat"} & set(prepared.columns))
        self.assertEqual(
            set(prepared.columns),
            set(lade_research.OUTPUT_COLUMNS),
        )
        self.assertEqual(prepared[lade_research.TARGET_COLUMN].iloc[0], 204.0)
        self.assertEqual(report["raw_ids_and_locations_exported"], False)
        self.assertEqual(report["source_dataset"], "Cainiao-AI/LaDe-D")

    def test_rejects_duplicate_package_ids_and_invalid_or_inconsistent_dates(self) -> None:
        rows = [
            source_row(1),
            source_row(1, accept_time="09-25 08:00:00"),
            source_row(2, accept_time="bad"),
            source_row(3, delivery_time="09-26 11:32:00"),
            source_row(4, accept_time="09-26 08:00:00"),
            source_row(5, delivery_time="09-25 07:00:00"),
            source_row(6, ds=2313),
            source_row(7, accept_time=None),
        ]
        prepared, report = lade_research.prepare_records(
            pd.DataFrame(rows), target_records=100
        )

        self.assertEqual(len(prepared), 0)
        self.assertEqual(report["duplicate_package_id_rows_excluded"], 2)
        self.assertEqual(report["invalid_rows_excluded_by_reason"], {
            "accept_time_after_delivery_date": 1,
            "delivery_time_ds_date_mismatch": 1,
            "missing_or_invalid_accept_time": 2,
            "missing_or_invalid_delivery_date": 1,
            "non_positive_or_invalid_duration": 1,
        })
        self.assertEqual(report["valid_unique_records_after_cleaning"], 0)

    def test_duration_uses_genuine_accept_and_delivery_time_across_midnight(self) -> None:
        row = source_row(
            1,
            accept_time="09-24 23:30:00",
            delivery_time="09-25 01:00:00",
            ds=925,
        )
        prepared, _ = lade_research.prepare_records(pd.DataFrame([row]), target_records=1)
        self.assertEqual(prepared.iloc[0][lade_research.TARGET_COLUMN], 90.0)

    def test_cleaning_requires_enough_unique_valid_rows(self) -> None:
        prepared, report = lade_research.prepare_records(
            pd.DataFrame([source_row(1), source_row(2)]),
            target_records=3,
        )
        self.assertEqual(len(prepared), 2)
        self.assertFalse(report["target_records_available"])

    def test_excludes_records_outside_documented_source_date_coverage(self) -> None:
        row = source_row(
            1,
            accept_time="04-30 23:00:00",
            delivery_time="05-01 01:00:00",
            ds=501,
        )
        prepared, report = lade_research.prepare_records(pd.DataFrame([row]), target_records=1)

        self.assertEqual(len(prepared), 0)
        self.assertEqual(
            report["invalid_rows_excluded_by_reason"][
                "accept_time_outside_documented_source_coverage"
            ],
            1,
        )

    def test_chronological_split_keeps_identical_accept_times_together(self) -> None:
        rows = []
        for hour in range(8, 20):
            rows.append(source_row(
                hour,
                accept_time=f"09-25 {hour:02d}:08:00",
                delivery_time=f"09-25 {hour + 3:02d}:32:00",
                ds=925,
            ))
        rows.extend([
            source_row(100, accept_time="09-25 08:08:00", delivery_time="09-25 11:32:00", ds=925),
            source_row(101, accept_time="09-25 08:08:00", delivery_time="09-25 11:32:00", ds=925),
            source_row(102, accept_time="09-25 08:08:00", delivery_time="09-25 11:32:00", ds=925),
        ])
        prepared, _ = lade_research.prepare_records(pd.DataFrame(rows), target_records=100)
        train, validation, test = lade_research.split_chronologically(prepared)

        shared_utc = datetime(2022, 9, 25, 8, 8, tzinfo=ZoneInfo("Asia/Shanghai")) \
            .astimezone(ZoneInfo("UTC")).isoformat()
        split_names = []
        for name, split in (("train", train), ("validation", validation), ("test", test)):
            if shared_utc in set(split["accept_time_utc"]):
                split_names.append(name)
        self.assertEqual(len(split_names), 1)
        self.assertTrue(len(train) and len(validation) and len(test))

    def test_model_evaluation_uses_only_acceptance_features_and_reports_baseline(self) -> None:
        rows = []
        for index in range(120):
            day = index // 4 + 1
            hour = 6 + (index % 4) * 4
            delivery_hour = hour + 3
            rows.append(source_row(
                index,
                accept_time=f"09-{day:02d} {hour:02d}:08:00",
                delivery_time=f"09-{day:02d} {delivery_hour:02d}:32:00",
                ds=int(f"9{day:02d}"),
            ))
        prepared, _ = lade_research.prepare_records(pd.DataFrame(rows), target_records=120)
        metrics = lade_research.evaluate_models(prepared)

        self.assertEqual(metrics["split_sizes"]["train"] + metrics["split_sizes"]["validation"] + metrics["split_sizes"]["test"], 120)
        self.assertEqual(metrics["features"], lade_research.FEATURE_COLUMNS)
        self.assertNotIn(lade_research.TARGET_COLUMN, metrics["features"])
        self.assertIn("median_baseline", metrics["test_metrics"])
        self.assertEqual(
            metrics["selected_model"],
            min(
                metrics["validation_metrics"],
                key=lambda name: metrics["validation_metrics"][name]["mae_minutes"],
            ),
        )
        self.assertIn(metrics["status"], {"model_beats_baseline", "model_does_not_beat_baseline"})
        self.assertIn("no model artifact saved", metrics["training_scope"])


if __name__ == "__main__":
    unittest.main()
