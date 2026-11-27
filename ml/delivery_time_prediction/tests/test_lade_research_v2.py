"""Tests for the all-valid LaDe-D rolling evaluation workflow."""

from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from src import lade_research_v2 as research


def make_dataset() -> pd.DataFrame:
    rows = []
    source_row_number = 1
    for month in range(5, 11):
        days = 30 if month in (6, 9) else 31
        if month == 10:
            days = 28
        for day in range(1, days + 1):
            for hour in (7, 9, 12, 15, 18):
                timestamp = datetime(2022, month, day, hour, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
                duration = 180 - (hour * 3) + month
                rows.append({
                    "accept_time_utc": timestamp.astimezone(ZoneInfo("UTC")).isoformat(),
                    "delivery_time_utc": timestamp.astimezone(ZoneInfo("UTC")).isoformat(),
                    "accept_hour_cst": hour,
                    research.TARGET_COLUMN: float(duration),
                    "source_row_number": source_row_number,
                })
                source_row_number += 1
    return research.add_acceptance_features(pd.DataFrame(rows))


class LaDeResearchV2Tests(unittest.TestCase):
    def test_feature_engineering_uses_acceptance_time_only(self) -> None:
        frame = pd.DataFrame({
            "accept_time_utc": ["2022-05-01T00:00:00+00:00"],
            "delivery_time_utc": ["2022-05-01T04:00:00+00:00"],
            "delivery_duration_minutes": [240.0],
            "order_id": [123],
        })
        featured = research.add_acceptance_features(frame)
        self.assertEqual(featured["accept_hour_cst"].iloc[0], 8)
        self.assertEqual(featured["accept_minute_of_day"].iloc[0], 480)
        self.assertAlmostEqual(featured["accept_time_sin"].iloc[0], np.sin(2 * np.pi / 3))
        self.assertNotIn("order_id", research.FEATURE_COLUMNS)
        self.assertNotIn("delivery_duration_minutes", research.FEATURE_COLUMNS)
        self.assertNotIn("aoi_type", research.FEATURE_COLUMNS)
        self.assertNotIn("region_id", research.FEATURE_COLUMNS)

    def test_baselines_are_fitted_only_from_training_rows(self) -> None:
        training = pd.DataFrame({
            "accept_hour_cst": [8] * 40 + [9] * 40,
            research.TARGET_COLUMN: [10.0] * 40 + [100.0] * 40,
        })
        evaluation = pd.DataFrame({"accept_hour_cst": [8, 9, 10]})
        predictions, details = research._time_of_day_median_predictions(training, evaluation)
        np.testing.assert_array_equal(predictions, [10.0, 100.0, 55.0])
        self.assertEqual(details["hourly_bins_learned"], 2)

    def test_hourly_baseline_falls_back_when_training_bin_is_small(self) -> None:
        training = pd.DataFrame({
            "accept_hour_cst": [8, 8, 9],
            research.TARGET_COLUMN: [10.0, 20.0, 100.0],
        })
        evaluation = pd.DataFrame({"accept_hour_cst": [8]})
        predictions, details = research._time_of_day_median_predictions(training, evaluation)
        np.testing.assert_array_equal(predictions, [20.0])
        self.assertEqual(details["hourly_bins_learned"], 0)

    def test_calendar_partitions_keep_equal_acceptance_timestamps_together(self) -> None:
        dataset = make_dataset()
        train = research._calendar_partition(dataset, None, "2022-05-31")
        validation = research._time_block_partition(dataset, 6)
        test = research._calendar_partition(dataset, "2022-09-01", "2022-10-31")
        research._assert_disjoint_timestamps(train, validation, test)
        self.assertEqual(len(train), 31 * 5)
        self.assertEqual(len(validation), 30 * 5)
        self.assertTrue(pd.to_datetime(test["accept_time_utc"], utc=True).min()
                        > pd.to_datetime(validation["accept_time_utc"], utc=True).max())

    def test_evaluation_has_rolling_folds_later_month_test_and_all_baselines(self) -> None:
        report = research.evaluate_all_valid(make_dataset())
        self.assertEqual(len(report["rolling_validation"]["folds"]), 3)
        self.assertEqual(report["final_test"]["training_end_cst"], "2022-08-31")
        self.assertEqual(report["final_test"]["test_start_cst"], "2022-09-01")
        self.assertEqual(set(report["final_test"]["monthly_metrics"]), {"9", "10"})
        for fold in report["rolling_validation"]["folds"]:
            self.assertIn("global_median_baseline", fold["metrics"])
            self.assertIn("time_of_day_median_baseline", fold["metrics"])
            self.assertIn("gradient_boosting_absolute_error", fold["metrics"])
            self.assertIn("random_forest_absolute_error", fold["metrics"])
        self.assertIn("acceptance_hour_metrics", report["final_test"])
        self.assertFalse(report["validation_and_test_targets_used_to_construct_baselines"])
        self.assertEqual(report["aoi_type_decision"].startswith("excluded:"), True)

    def test_sklearn_supports_the_required_absolute_error_objectives(self) -> None:
        factories = research._model_factories()
        self.assertEqual(
            factories["gradient_boosting_absolute_error"]().get_params()["loss"],
            "absolute_error",
        )
        self.assertEqual(
            factories["random_forest_absolute_error"]().get_params()["criterion"],
            "absolute_error",
        )


if __name__ == "__main__":
    unittest.main()
