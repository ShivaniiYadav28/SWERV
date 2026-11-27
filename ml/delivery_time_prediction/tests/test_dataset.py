"""Checks for safe lifecycle extraction and assignment-time coordinates."""

from __future__ import annotations

import unittest
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import numpy as np
import pandas as pd

from src import dataset, training


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
PICKUP_COORDINATES = {"latitude": 45.5, "longitude": -122.6}
DESTINATION_COORDINATES = {"latitude": 45.6, "longitude": -122.7}


def timestamp(minutes_after_start: int) -> datetime:
    return START + timedelta(minutes=minutes_after_start)


def assignment_event(
    agent_id: str = "agent-a",
    assigned_after: int = 1,
    previous_agent_id: str | None = None,
    coordinates: dict | None = None,
    include_snapshot: bool = True,
) -> dict:
    new_value = {"agentId": agent_id}
    if include_snapshot:
        new_value["coordinates"] = coordinates if coordinates is not None else {
            "pickup": PICKUP_COORDINATES,
            "destination": DESTINATION_COORDINATES,
        }
    return {
        "dispatchRequestId": "delivery-1",
        "eventType": "assignment_changed",
        "createdAt": timestamp(assigned_after),
        "previousValue": {"agentId": previous_agent_id},
        "newValue": new_value,
    }


def status_event(status: str, created_after: int) -> dict:
    return {
        "dispatchRequestId": "delivery-1",
        "eventType": "status_changed",
        "createdAt": timestamp(created_after),
        "newValue": {"status": status},
    }


def completed_delivery(
    *,
    assigned_agent: str = "agent-a",
    include_snapshot: bool = True,
    current_pickup: dict | None = None,
    current_destination: dict | None = None,
) -> tuple[dict, list[dict]]:
    request = {
        "_id": "delivery-1",
        "status": "delivered",
        "createdAt": START,
        "assignedAgent": assigned_agent,
        "priority": "standard",
        "pickup": current_pickup or PICKUP_COORDINATES,
        "delivery": current_destination or DESTINATION_COORDINATES,
        "package": {"category": "parcel", "weightKg": 2, "quantity": 1},
    }
    events = [
        assignment_event(include_snapshot=include_snapshot),
        status_event("assigned", 2),
        status_event("picked_up", 5),
        status_event("in_transit", 10),
        status_event("delivered", 30),
    ]
    return request, events


class DatasetExtractionTests(unittest.TestCase):
    def extract(self, request: dict, events: list[dict]):
        return dataset.prepare_dataset([request], events)

    def test_uses_assignment_coordinate_snapshot_instead_of_current_values(self) -> None:
        snapshot_pickup = {"latitude": 40.0, "longitude": -70.0}
        snapshot_destination = {"latitude": 40.2, "longitude": -70.2}
        request, events = completed_delivery(
            current_pickup={"latitude": 10.0, "longitude": 10.0},
            current_destination={"latitude": 11.0, "longitude": 11.0},
        )
        events[0]["newValue"]["coordinates"] = {
            "pickup": snapshot_pickup,
            "destination": snapshot_destination,
        }
        events.append({
            "dispatchRequestId": request["_id"],
            "eventType": "locations_changed",
            "createdAt": timestamp(4),
        })

        dataframe, report = self.extract(request, events)

        self.assertEqual(len(dataframe), 1)
        self.assertEqual(dataframe.loc[0, "pickup_latitude"], 40.0)
        self.assertEqual(dataframe.loc[0, "pickup_longitude"], -70.0)
        self.assertEqual(dataframe.loc[0, "destination_latitude"], 40.2)
        self.assertEqual(report["assignment_coordinate_snapshot_rows"], 1)
        self.assertEqual(report["legacy_coordinates_omitted_due_to_location_history"], 0)

    def test_omits_legacy_coordinates_after_a_location_change(self) -> None:
        request, events = completed_delivery(include_snapshot=False)
        events.append({
            "dispatchRequestId": request["_id"],
            "eventType": "locations_changed",
            "createdAt": timestamp(3),
        })

        dataframe, report = self.extract(request, events)

        self.assertEqual(len(dataframe), 1)
        self.assertTrue(np.isnan(dataframe.loc[0, "pickup_latitude"]))
        self.assertTrue(np.isnan(dataframe.loc[0, "straight_line_distance_km"]))
        self.assertEqual(report["legacy_coordinates_omitted_due_to_location_history"], 1)

    def test_uses_legacy_coordinates_when_no_later_location_change_exists(self) -> None:
        request, events = completed_delivery(include_snapshot=False)

        dataframe, _ = self.extract(request, events)

        self.assertEqual(dataframe.loc[0, "pickup_latitude"], PICKUP_COORDINATES["latitude"])
        self.assertTrue(np.isfinite(dataframe.loc[0, "straight_line_distance_km"]))

    def test_uses_latest_reassignment_and_its_snapshot(self) -> None:
        request, events = completed_delivery(assigned_agent="agent-b")
        final_snapshot = {
            "pickup": {"latitude": 41.0, "longitude": -71.0},
            "destination": {"latitude": 41.1, "longitude": -71.1},
        }
        events[0]["newValue"]["coordinates"] = {
            "pickup": PICKUP_COORDINATES,
            "destination": DESTINATION_COORDINATES,
        }
        events.insert(1, assignment_event(
            agent_id="agent-b",
            assigned_after=3,
            previous_agent_id="agent-a",
            coordinates=final_snapshot,
        ))

        dataframe, report = self.extract(request, events)

        self.assertEqual(len(dataframe), 1)
        self.assertEqual(dataframe.loc[0, "pickup_latitude"], 41.0)
        self.assertEqual(dataframe.loc[0, dataset.TARGET_COLUMN], 27.0)
        self.assertEqual(report["invalid_rows_excluded"], 0)

    def test_rejects_a_reassignment_chain_that_does_not_match(self) -> None:
        request, events = completed_delivery(assigned_agent="agent-b")
        events.insert(1, assignment_event(
            agent_id="agent-b",
            assigned_after=3,
            previous_agent_id="unexpected-agent",
        ))

        dataframe, report = self.extract(request, events)

        self.assertTrue(dataframe.empty)
        self.assertEqual(report["invalid_row_reasons"], {"inconsistent_reassignment_history": 1})

    def test_rejects_a_final_assignment_that_does_not_match_the_request(self) -> None:
        request, events = completed_delivery(assigned_agent="another-agent")

        dataframe, report = self.extract(request, events)

        self.assertTrue(dataframe.empty)
        self.assertEqual(
            report["invalid_row_reasons"],
            {"last_assignment_does_not_match_completed_agent": 1},
        )

    def test_reports_missing_assignment_pickup_and_delivery_events(self) -> None:
        missing_assignment_request, missing_assignment = completed_delivery()
        missing_assignment = [
            event for event in missing_assignment if event["eventType"] != "assignment_changed"
        ]
        missing_pickup_request, missing_pickup = completed_delivery()
        missing_pickup = [
            event for event in missing_pickup
            if event.get("newValue", {}).get("status") != "picked_up"
        ]
        missing_delivery_request, missing_delivery = completed_delivery()
        missing_delivery = [
            event for event in missing_delivery
            if event.get("newValue", {}).get("status") != "delivered"
        ]

        for request, events, expected_reason in [
            (missing_assignment_request, missing_assignment, "missing_assignment_event"),
            (missing_pickup_request, missing_pickup, "missing_picked_up_event"),
            (missing_delivery_request, missing_delivery, "missing_delivered_event"),
        ]:
            with self.subTest(reason=expected_reason):
                dataframe, report = self.extract(request, events)
                self.assertTrue(dataframe.empty)
                self.assertEqual(report["invalid_row_reasons"], {expected_reason: 1})

    def test_rejects_duplicate_pickup_and_delivery_events(self) -> None:
        for duplicated_status, reason in [
            ("picked_up", "duplicate_picked_up_event"),
            ("delivered", "duplicate_delivered_event"),
        ]:
            request, events = completed_delivery()
            events.append(status_event(duplicated_status, 6 if duplicated_status == "picked_up" else 31))
            with self.subTest(status=duplicated_status):
                dataframe, report = self.extract(request, events)
                self.assertTrue(dataframe.empty)
                self.assertEqual(report["invalid_row_reasons"], {reason: 1})

    def test_rejects_incorrect_lifecycle_order(self) -> None:
        request, events = completed_delivery()
        events = [
            event for event in events
            if event.get("newValue", {}).get("status") != "in_transit"
        ]
        events.append(status_event("in_transit", 4))

        dataframe, report = self.extract(request, events)

        self.assertTrue(dataframe.empty)
        self.assertEqual(report["invalid_row_reasons"], {"incorrect_lifecycle_event_order": 1})

    def test_rejects_non_positive_assignment_to_delivery_duration(self) -> None:
        request, events = completed_delivery()
        events[0]["createdAt"] = timestamp(30)
        events[0]["newValue"]["agentId"] = "agent-a"

        dataframe, report = self.extract(request, events)

        self.assertTrue(dataframe.empty)
        self.assertEqual(
            report["invalid_row_reasons"],
            {"non_positive_assignment_to_delivery_duration": 1},
        )

    def test_rejects_invalid_coordinates_in_an_assignment_snapshot(self) -> None:
        request, events = completed_delivery()
        events[0]["newValue"]["coordinates"]["pickup"] = {
            "latitude": 91,
            "longitude": -122.6,
        }

        dataframe, report = self.extract(request, events)

        self.assertTrue(dataframe.empty)
        self.assertEqual(report["invalid_row_reasons"], {"invalid_pickup_coordinates": 1})

    def test_model_features_exclude_target_and_post_assignment_values(self) -> None:
        request, events = completed_delivery()
        dataframe, _ = self.extract(request, events)

        features = training.build_features(dataframe)

        self.assertNotIn(dataset.TARGET_COLUMN, features.columns)
        self.assertFalse({"picked_up_at", "in_transit_at", "delivered_at", "final_status"} & set(features.columns))

    def test_quality_report_includes_training_progress(self) -> None:
        request, events = completed_delivery()

        _, report = self.extract(request, events)

        self.assertEqual(report["total_delivered_requests"], 1)
        self.assertEqual(report["valid_training_records"], 1)
        self.assertEqual(report["records_with_complete_assignment_time_features"], 1)
        self.assertEqual(report["minimum_training_records"], training.MINIMUM_RECORDS_FOR_TRAINING)
        self.assertEqual(report["additional_valid_records_needed"], 199)
        self.assertEqual(
            report["minimum_chronological_test_set_size"],
            training.MINIMUM_TEST_RECORDS,
        )
        self.assertIsNone(report["planned_chronological_test_set_size"])

    def test_real_export_requires_matching_pod_delivery_timestamp(self) -> None:
        request, events = completed_delivery()
        pod = {
            "_id": "pod-1",
            "dispatchRequestId": request["_id"],
            "deliveredAt": timestamp(30),
        }

        dataframe, report = dataset.prepare_dataset([request], events, [pod])

        self.assertEqual(len(dataframe), 1)
        self.assertEqual(dataframe.loc[0, "dispatch_id"], "delivery-1")
        self.assertEqual(dataframe.loc[0, "pod_id"], "pod-1")
        self.assertEqual(dataframe.loc[0, "pod_delivered_at"], timestamp(30).isoformat())
        self.assertEqual(report["pod_timestamp_conflicts"], 0)
        self.assertEqual(dataframe.columns.tolist(), [
            *dataset.REAL_FEATURE_COLUMNS,
            dataset.TARGET_COLUMN,
            "dispatch_id",
            "pod_id",
            "lifecycle_delivered_at",
            "pod_delivered_at",
        ])
        self.assertNotIn("dispatch_id", dataset.REAL_FEATURE_COLUMNS)
        self.assertNotIn("pod_id", dataset.REAL_FEATURE_COLUMNS)
        self.assertFalse(set(dataset.LOCATION_COLUMNS) & set(dataframe.columns))

    def test_real_export_excludes_missing_conflicting_and_duplicate_pods(self) -> None:
        request, events = completed_delivery()
        missing, _ = completed_delivery()
        missing["_id"] = "missing-pod"
        conflicting, _ = completed_delivery()
        conflicting["_id"] = "conflicting-pod"
        duplicate, _ = completed_delivery()
        duplicate["_id"] = "duplicate-pod"
        pods = [
            {"_id": "pod-valid", "dispatchRequestId": "delivery-1", "deliveredAt": timestamp(30)},
            {"_id": "pod-conflict", "dispatchRequestId": "conflicting-pod", "deliveredAt": timestamp(31)},
            {"_id": "pod-duplicate-a", "dispatchRequestId": "duplicate-pod", "deliveredAt": timestamp(30)},
            {"_id": "pod-duplicate-b", "dispatchRequestId": "duplicate-pod", "deliveredAt": timestamp(30)},
        ]
        requests = [request, missing, conflicting, duplicate]
        all_events = []
        for current_request in requests:
            current_events = [dict(event) for event in events]
            for event in current_events:
                event["dispatchRequestId"] = current_request["_id"]
            all_events.extend(current_events)

        dataframe, report = dataset.prepare_dataset(
            requests, all_events, pods
        )

        self.assertEqual(dataframe["dispatch_id"].tolist(), ["delivery-1"])
        self.assertEqual(report["invalid_row_reasons"], {
            "duplicate_pod_records": 1,
            "missing_pod_delivery_timestamp": 1,
            "pod_lifecycle_delivery_conflict": 1,
        })
        self.assertEqual(report["incomplete_pod_records"], 1)
        self.assertEqual(report["pod_timestamp_conflicts"], 1)

    def test_real_export_splits_chronologically_and_writes_hashed_manifest(self) -> None:
        rows = pd.DataFrame({
            "assigned_at": [
                (START + timedelta(hours=index)).isoformat() for index in range(20)
            ],
            "lifecycle_delivered_at": [
                (START + timedelta(hours=index)).isoformat() for index in range(20)
            ],
            "dispatch_id": [f"dispatch-{index}" for index in range(20)],
            "pod_id": [f"pod-{index}" for index in range(20)],
        })

        split_data = dataset.add_chronological_splits(rows)
        self.assertEqual(split_data["dataset_split"].tolist(),
                         ["train"] * 14 + ["validation"] * 3 + ["test"] * 3)
        with tempfile.TemporaryDirectory() as temporary_directory:
            split_data["pickup_latitude"] = 47.0
            split_data["destination_longitude"] = -122.0
            csv_path, report_path, manifest_path = dataset.write_real_outputs(
                split_data,
                {"valid_training_records": len(split_data)},
                Path(temporary_directory),
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            exported = pd.read_csv(csv_path)
            self.assertEqual(manifest["synthetic_rows"], 0)
            self.assertFalse(set(dataset.LOCATION_COLUMNS) & set(exported.columns))
            self.assertEqual(manifest["feature_columns"], dataset.REAL_FEATURE_COLUMNS)
            self.assertEqual(manifest["csv_sha256"], dataset._sha256_file(csv_path))
            self.assertEqual(
                manifest["quality_report_sha256"],
                dataset._sha256_file(report_path),
            )

    def test_real_fetch_streams_projected_records_and_closes_read_only_client(self) -> None:
        class FakeCursor(list):
            def batch_size(self, _size: int):
                return self

        class ReadOnlyCollection:
            def __init__(self, rows: list[dict]):
                self.rows = rows
                self.calls = []

            def find(self, query: dict, projection: dict):
                self.calls.append((query, projection))
                return FakeCursor(self.rows)

        class ReadOnlyDatabase:
            def __init__(self):
                self.collections = {
                    "dispatchrequests": ReadOnlyCollection([
                        {"_id": "real", "dataSource": "operational"},
                        {"_id": "demo", "dataSource": "synthetic"},
                    ]),
                    "dispatchrequestactivities": ReadOnlyCollection([]),
                    "proofofdeliveries": ReadOnlyCollection([]),
                }

            def __getitem__(self, name: str):
                return self.collections[name]

        class ReadOnlyClient:
            def __init__(self):
                self.database = ReadOnlyDatabase()
                self.closed = False

            def __getitem__(self, _name: str):
                return self.database

            def close(self):
                self.closed = True

        client = ReadOnlyClient()
        with patch.object(dataset, "MongoClient", return_value=client):
            requests, activities, pods, excluded, unknown = dataset.fetch_real_completed_records(
                "hidden", "test"
            )

        self.assertEqual([row["_id"] for row in requests], ["real"])
        self.assertEqual((activities, pods, excluded, unknown), ([], [], 1, 0))
        self.assertTrue(client.closed)
        self.assertEqual(
            client.database.collections["proofofdeliveries"].calls[0][1],
            dataset.POD_PROJECTION,
        )
        self.assertIn("proofofdeliveries", client.database.collections)
        self.assertNotIn("proofOfDeliveries", client.database.collections)
        self.assertNotIn("photo", dataset.POD_PROJECTION)
        self.assertNotIn("signature", dataset.POD_PROJECTION)
        self.assertFalse(set(dataset.LOCATION_COLUMNS) & set(dataset.REQUEST_PROJECTION))
        self.assertNotIn("pickup.latitude", dataset.REQUEST_PROJECTION)
        self.assertNotIn("delivery.latitude", dataset.REQUEST_PROJECTION)
        self.assertNotIn("newValue.coordinates", dataset.ACTIVITY_PROJECTION)

    def test_real_fetch_excludes_unknown_provenance(self) -> None:
        class FakeCursor(list):
            def batch_size(self, _size: int):
                return self

        class ReadOnlyCollection:
            def __init__(self, rows: list[dict]):
                self.rows = rows

            def find(self, _query: dict, **_kwargs):
                return FakeCursor(self.rows)

        class ReadOnlyDatabase:
            def __init__(self):
                self.collections = {
                    "dispatchrequests": ReadOnlyCollection([
                        {"_id": "real", "dataSource": "operational"},
                        {"_id": "synthetic", "dataSource": "synthetic"},
                        {"_id": "synthetic-fixture", "dataSource": "synthetic_fixture"},
                        {"_id": "unmarked"},
                        {"_id": "unknown", "dataSource": "imported"},
                    ]),
                    "dispatchrequestactivities": ReadOnlyCollection([]),
                    "proofofdeliveries": ReadOnlyCollection([]),
                }

            def __getitem__(self, name: str):
                return self.collections[name]

        class ReadOnlyClient:
            def __init__(self):
                self.database = ReadOnlyDatabase()

            def __getitem__(self, _name: str):
                return self.database

            def close(self):
                pass

        with patch.object(dataset, "MongoClient", return_value=ReadOnlyClient()):
            requests, _, _, synthetic_count, unknown_count = (
                dataset.fetch_real_completed_records("hidden", "test")
            )

        self.assertEqual([request["_id"] for request in requests], ["real"])
        self.assertEqual(synthetic_count, 2)
        self.assertEqual(unknown_count, 2)

    def test_equal_assignment_timestamps_never_cross_split_boundaries(self) -> None:
        assignment_times = [
            START + timedelta(hours=index) for index in range(13)
        ] + [START + timedelta(hours=13)] * 3 + [
            START + timedelta(hours=index) for index in range(14, 18)
        ]
        rows = pd.DataFrame({
            "assigned_at": [timestamp_value.isoformat() for timestamp_value in assignment_times],
            "dispatch_id": [f"dispatch-{index}" for index in range(len(assignment_times))],
        })

        split_data = dataset.add_chronological_splits(rows)
        shared_timestamp_splits = split_data.loc[
            split_data["assigned_at"] == (START + timedelta(hours=13)).isoformat(),
            "dataset_split",
        ].unique()

        self.assertEqual(len(shared_timestamp_splits), 1)
        self.assertEqual(set(split_data["dataset_split"]), {"train", "validation", "test"})

    def test_training_threshold_and_chronological_rules_are_unchanged(self) -> None:
        self.assertEqual(dataset.MINIMUM_TRAINING_RECORDS, 200)
        self.assertEqual(training.MINIMUM_RECORDS_FOR_TRAINING, 200)
        self.assertEqual(dataset.MINIMUM_CHRONOLOGICAL_TEST_RECORDS, 40)
        self.assertEqual(training.MINIMUM_TEST_RECORDS, 40)
        self.assertEqual(training.TEST_FRACTION, 0.20)

    def test_check_mode_prints_progress_without_writing_dataset_files(self) -> None:
        request, events = completed_delivery()
        pod = {"_id": "pod-1", "dispatchRequestId": request["_id"], "deliveredAt": timestamp(30)}
        output = StringIO()
        with (
            patch.object(dataset, "get_connection_settings", return_value=("hidden", None)),
            patch.object(
                dataset,
                "fetch_real_completed_records",
                return_value=([request], events, [pod], 0, 0),
            ) as fetch,
            patch.object(dataset, "write_real_outputs") as write,
            patch.object(sys, "argv", ["dataset.py", "--check"]),
            redirect_stdout(output),
        ):
            dataset.main()

        report = json.loads(output.getvalue())
        fetch.assert_called_once_with("hidden", None)
        write.assert_not_called()
        self.assertFalse(report["dataset_files_written"])
        self.assertEqual(report["valid_training_records"], 1)

    def test_database_extraction_uses_only_find_queries(self) -> None:
        delivered_request = {"_id": "delivery-1", "status": "delivered"}

        class ReadOnlyCollection:
            def __init__(self, rows: list[dict]):
                self.rows = rows
                self.find_calls = []

            def find(self, query: dict, projection: dict | None = None):
                self.find_calls.append((query, projection))
                return iter(self.rows)

        class ReadOnlyDatabase:
            def __init__(self):
                self.collections = {
                    "dispatchrequests": ReadOnlyCollection([delivered_request]),
                    "dispatchrequestactivities": ReadOnlyCollection([]),
                }

            def __getitem__(self, collection_name: str):
                return self.collections[collection_name]

        class ReadOnlyClient:
            def __init__(self):
                self.database = ReadOnlyDatabase()
                self.was_closed = False

            def __getitem__(self, _database_name: str):
                return self.database

            def close(self):
                self.was_closed = True

        client = ReadOnlyClient()
        with patch.object(dataset, "MongoClient", return_value=client):
            requests, activities = dataset.fetch_completed_requests("hidden", "swerv")

        self.assertEqual(requests, [delivered_request])
        self.assertEqual(activities, [])
        self.assertEqual(len(client.database.collections["dispatchrequests"].find_calls), 1)
        self.assertEqual(len(client.database.collections["dispatchrequestactivities"].find_calls), 1)
        self.assertTrue(client.was_closed)


if __name__ == "__main__":
    unittest.main()
