from datetime import datetime, timezone

import pytest

from app.actions.transformers import filter_new_observations, parse_timestamp, transform_assets

# Shaped like a live GET /v1/organisation/{id}/asset item
ASSET = {
    "id": 70968,
    "code": "AAK 954 SF",
    "name": "AAK 954 SF (Landcruiser, Cons)",
    "assetTypeId": 6,
    "allocatedDriverId": None,
    "batteryLevelStatus": 0,
    "lastLatitude": -16.123456789,
    "lastLongitude": 29.987654321,
    "lastConnectedUtc": "2026-12-16T17:15:54.287",
    "speedKmH": 0,
    "heading": 285,
    "inTrip": False,
    "isEnabled": True,
    "statusHumanized": "Parked",
}


@pytest.mark.parametrize("value,expected", [
    ("2026-12-16T17:15:54.287", datetime(2026, 12, 16, 17, 15, 54, 287000, tzinfo=timezone.utc)),
    ("2026-12-16T17:15:54", datetime(2026, 12, 16, 17, 15, 54, tzinfo=timezone.utc)),
    ("2026-12-16T17:15:54Z", datetime(2026, 12, 16, 17, 15, 54, tzinfo=timezone.utc)),
    ("2026-12-16T19:15:54+02:00", datetime(2026, 12, 16, 17, 15, 54, tzinfo=timezone.utc)),
    ("2026-12-16T17:15:54.1234567", datetime(2026, 12, 16, 17, 15, 54, 123456, tzinfo=timezone.utc)),
])
def test_parse_timestamp_reads_api_values_as_utc(value, expected):
    assert parse_timestamp(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "not a date", 1771582530, {}])
def test_parse_timestamp_returns_none_for_unusable_values(value):
    assert parse_timestamp(value) is None


def test_asset_becomes_the_observation_v1_sent():
    observations, skipped = transform_assets([ASSET], "vehicle")
    assert skipped == 0
    assert observations == [{
        "source": "70968",
        "source_name": "AAK 954 SF (Landcruiser, Cons)",
        "type": "6",
        "subject_type": "vehicle",
        "recorded_at": "2026-12-16T17:15:54.287000+00:00",
        "location": {"lat": -16.123456789, "lon": 29.987654321},
        "additional": {"speedKmH": 0, "heading": 285, "statusHumanized": "Parked"},
    }]


def test_source_is_the_asset_id_whatever_the_code():
    [before], _ = transform_assets([{**ASSET, "code": None}], "vehicle")
    [after], _ = transform_assets([{**ASSET, "code": "NEW 123"}], "vehicle")
    assert before["source"] == after["source"] == "70968"


def test_missing_name_and_type_fall_back():
    [observation], _ = transform_assets([{**ASSET, "name": None, "assetTypeId": None}], "vehicle")
    assert observation["source_name"] == "70968"
    assert observation["type"] == "tracking-device"


def test_empty_additional_values_are_left_out():
    asset = {**ASSET, "speedKmH": None, "statusHumanized": None}
    [observation], _ = transform_assets([asset], "vehicle")
    assert observation["additional"] == {"heading": 285}


@pytest.mark.parametrize("override", [
    {"id": None},
    {"id": "  "},
    {"lastLatitude": None},
    {"lastLongitude": None},
    {"lastLatitude": 0, "lastLongitude": 0},
    {"lastLatitude": 91},
    {"lastLongitude": -181},
    {"lastLatitude": "north"},
    {"lastLatitude": float("nan")},
    {"lastLatitude": True},
    {"lastConnectedUtc": None},
    {"lastConnectedUtc": "yesterday"},
])
def test_assets_without_a_usable_position_are_skipped_and_counted(override):
    assert transform_assets([{**ASSET, **override}], "vehicle") == ([], 1)


@pytest.mark.parametrize("value", ["1970-01-01T00:00:00", "1999-12-31T23:59:59", "2026-12-18T00:00:00"])
def test_impossible_times_are_skipped(value):
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert transform_assets([{**ASSET, "lastConnectedUtc": value}], "vehicle", now=now) == ([], 1)


def test_a_clock_slightly_ahead_is_kept():
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    observations, skipped = transform_assets([{**ASSET, "lastConnectedUtc": "2026-12-16T18:00:00"}], "vehicle", now=now)
    assert len(observations) == 1 and skipped == 0


@pytest.mark.parametrize("override", [
    {"lastConnectedUtc": "0001-01-01T00:00:00+05:00"},
    {"lastLatitude": 10 ** 400},
])
def test_values_too_large_to_convert_are_skipped(override):
    assert transform_assets([{**ASSET, **override}], "vehicle") == ([], 1)


def test_bad_records_are_skipped_and_the_rest_kept():
    records = [ASSET, "garbage", None, {**ASSET, "id": 2, "lastLatitude": None}]
    observations, skipped = transform_assets(records, "vehicle")
    assert [o["source"] for o in observations] == ["70968"]
    assert skipped == 3


def test_empty_input():
    assert transform_assets([], "vehicle") == ([], 0)
    assert transform_assets(None, "vehicle") == ([], 0)


def test_filter_new_observations_drops_positions_already_sent():
    observations, _ = transform_assets(
        [
            {**ASSET, "id": 1},
            {**ASSET, "id": 2, "lastConnectedUtc": "2026-12-16T17:20:00"},
            {**ASSET, "id": 3},
        ],
        "vehicle",
    )
    last_seen = {
        "1": "2026-12-16T17:15:54.287000+00:00",  # same fix as before: drop
        "2": "2026-12-16T17:15:54.287000+00:00",  # newer fix: keep
        # 3 never seen: keep
    }
    assert [o["source"] for o in filter_new_observations(observations, last_seen)] == ["3", "2"]


def test_filter_new_observations_keeps_one_position_per_source():
    observations, _ = transform_assets(
        [ASSET, {**ASSET, "lastConnectedUtc": "2026-12-16T17:30:00"}, ASSET], "vehicle",
    )
    [kept] = filter_new_observations(observations, {})
    assert kept["recorded_at"] == "2026-12-16T17:30:00+00:00"
