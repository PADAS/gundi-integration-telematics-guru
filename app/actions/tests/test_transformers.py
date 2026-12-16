from datetime import datetime, timezone

import pytest

from app.services.transformers import (
    filter_new_observations,
    parse_timestamp,
    transform_assets,
    transform_tagged_locations,
)

ASSET = {
    "id": 101,
    "code": "TG-101",
    "name": "Land Cruiser 1",
    "lastLatitude": -1.2920659,
    "lastLongitude": 36.8219462,
    "lastConnectedUtc": "2026-02-20T10:15:30Z",
    "speedKmH": 42,
    "heading": 180,
    "inTrip": True,
}

TAGGED = {
    "assetId": 555,
    "name": "Generator tag",
    "latitude": -2.5,
    "longitude": 37.25,
    "lastConnected": "2026-02-20T10:15:30.1234567",
    "temperature": 21.5,
    "batteryVoltage": 3.1,
}


@pytest.mark.parametrize("value,expected", [
    ("2026-02-20T10:15:30Z", datetime(2026, 2, 20, 10, 15, 30, tzinfo=timezone.utc)),
    ("2026-02-20T10:15:30", datetime(2026, 2, 20, 10, 15, 30, tzinfo=timezone.utc)),
    ("2026-02-20T12:15:30+02:00", datetime(2026, 2, 20, 10, 15, 30, tzinfo=timezone.utc)),
    ("2026-02-20T10:15:30.1234567Z", datetime(2026, 2, 20, 10, 15, 30, 123456, tzinfo=timezone.utc)),
    ("2026-02-20T10:15:30.5", datetime(2026, 2, 20, 10, 15, 30, 500000, tzinfo=timezone.utc)),
])
def test_parse_timestamp_accepts_api_variants(value, expected):
    assert parse_timestamp(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "not a date", 1771582530, {}])
def test_parse_timestamp_returns_none_for_unusable_values(value):
    assert parse_timestamp(value) is None


def test_transform_assets_maps_to_gundi_observation():
    assert transform_assets([ASSET], "vehicle") == [{
        "source": "101",
        "source_name": "Land Cruiser 1",
        "type": "tracking-device",
        "subject_type": "vehicle",
        "recorded_at": "2026-02-20T10:15:30+00:00",
        "location": {"lat": -1.292066, "lon": 36.821946},
        "additional": {"code": "TG-101", "speed_kmh": 42, "heading": 180, "in_trip": True},
    }]


def test_transform_assets_source_stays_the_same_when_code_changes():
    [before] = transform_assets([{**ASSET, "code": None}], "vehicle")
    [after] = transform_assets([{**ASSET, "code": "TG-999"}], "vehicle")
    assert before["source"] == after["source"] == "101"


def test_transform_assets_names_the_source_by_code_then_id():
    [by_code] = transform_assets([{**ASSET, "name": None}], "vehicle")
    assert by_code["source_name"] == "TG-101"
    asset = {k: v for k, v in ASSET.items() if k not in ("code", "name")}
    [by_id] = transform_assets([asset], "vehicle")
    assert by_id["source_name"] == "101"


def test_transform_assets_keeps_false_and_zero_values():
    [observation] = transform_assets([{**ASSET, "speedKmH": 0, "inTrip": False}], "vehicle")
    assert observation["additional"] == {"code": "TG-101", "speed_kmh": 0, "heading": 180, "in_trip": False}


@pytest.mark.parametrize("override", [
    {"lastLatitude": None},
    {"lastLongitude": None},
    {"lastLatitude": 0, "lastLongitude": 0},
    {"lastLatitude": 91},
    {"lastLatitude": "north"},
    {"lastConnectedUtc": None},
    {"lastConnectedUtc": "yesterday"},
    {"id": None},
])
def test_transform_assets_skips_records_that_cannot_be_observations(override):
    assert transform_assets([{**ASSET, **override}], "vehicle") == []


def test_transform_assets_skips_bad_records_and_keeps_the_rest():
    records = [ASSET, "garbage", None, {**ASSET, "id": 102, "lastLatitude": None}]
    assert [o["source"] for o in transform_assets(records, "vehicle")] == ["101"]


def test_transform_assets_handles_empty_input():
    assert transform_assets([], "vehicle") == []
    assert transform_assets(None, "vehicle") == []


def test_transform_tagged_locations_maps_to_gundi_observation():
    assert transform_tagged_locations([TAGGED], "asset") == [{
        "source": "555",
        "source_name": "Generator tag",
        "type": "tracking-device",
        "subject_type": "asset",
        "recorded_at": "2026-02-20T10:15:30.123456+00:00",
        "location": {"lat": -2.5, "lon": 37.25},
        "additional": {"temperature": 21.5, "battery_voltage": 3.1},
    }]


@pytest.mark.parametrize("override", [
    {"assetId": None}, {"latitude": None}, {"lastConnected": None},
])
def test_transform_tagged_locations_skips_incomplete_records(override):
    assert transform_tagged_locations([{**TAGGED, **override}], "asset") == []


def test_filter_new_observations_drops_positions_already_sent():
    observations = transform_assets(
        [
            ASSET,
            {**ASSET, "id": 102, "lastConnectedUtc": "2026-02-20T10:20:00Z"},
            {**ASSET, "id": 103},
        ],
        "vehicle",
    )
    last_seen = {
        "101": "2026-02-20T10:15:30+00:00",  # same fix as before: drop
        "102": "2026-02-20T10:15:30+00:00",  # newer fix: keep
        # 103 never seen: keep
    }
    assert [o["source"] for o in filter_new_observations(observations, last_seen)] == ["102", "103"]


def test_filter_new_observations_keeps_everything_when_state_is_unreadable():
    observations = transform_assets([ASSET], "vehicle")
    assert filter_new_observations(observations, {"TG-101": "corrupt"}) == observations
