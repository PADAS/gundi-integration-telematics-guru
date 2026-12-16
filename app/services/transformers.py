"""Map Telematics Guru API records to Gundi observations.

Pure functions: no I/O, no Gundi client. A record that cannot become a valid
observation (no position, no usable timestamp) is skipped and counted, never
guessed at, so one bad record does not fail the batch or invent a fix time.
"""
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SOURCE_TYPE = "tracking-device"

_FRACTION = re.compile(r"\.(\d+)")


def parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse an API timestamp into an aware UTC datetime, or None.

    Accepts a trailing "Z", any number of fractional digits, and timestamps
    with no offset, which are read as UTC (the API's fields are named *Utc).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    # datetime.fromisoformat on Python 3.10 takes at most 6 fractional digits
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _location(lat: Any, lon: Any) -> Optional[Dict[str, float]]:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    if lat == 0 and lon == 0:
        return None  # "no fix yet" on most trackers
    return {"lat": round(lat, 6), "lon": round(lon, 6)}


def _pick(record: Dict[str, Any], mapping: Dict[str, str]) -> Dict[str, Any]:
    """Copy the API fields named in `mapping` that are present, renamed."""
    return {new: record[old] for old, new in mapping.items() if record.get(old) is not None}


def _observation(source, source_name, subject_type, recorded_at, location, additional):
    return {
        "source": source,
        "source_name": source_name or source,
        "type": SOURCE_TYPE,
        "subject_type": subject_type,
        "recorded_at": recorded_at.isoformat(),
        "location": location,
        "additional": additional,
    }


def transform_asset(asset: Dict[str, Any], subject_type: str) -> Optional[Dict[str, Any]]:
    """One Asset (GET /v1/organisation/{id}/asset) to one observation.

    The source is the asset id: it never changes, while `code` (often the
    registration plate) is optional and can be added or edited later.
    """
    source = asset.get("id")
    location = _location(asset.get("lastLatitude"), asset.get("lastLongitude"))
    recorded_at = parse_timestamp(asset.get("lastConnectedUtc"))
    if source in (None, "") or location is None or recorded_at is None:
        return None
    additional = _pick(
        asset, {"code": "code", "speedKmH": "speed_kmh", "heading": "heading", "inTrip": "in_trip"}
    )
    return _observation(
        str(source), asset.get("name") or asset.get("code"), subject_type, recorded_at, location, additional
    )


def transform_tagged_location(item: Dict[str, Any], subject_type: str) -> Optional[Dict[str, Any]]:
    """One TaggedAssetDetailed (GET .../taggedAssetLocations) to one observation."""
    # TODO: confirm these field names against a live API response.
    source = item.get("assetId")
    location = _location(item.get("latitude"), item.get("longitude"))
    recorded_at = parse_timestamp(item.get("lastConnected"))
    if source in (None, "") or location is None or recorded_at is None:
        return None
    additional = _pick(item, {"temperature": "temperature", "batteryVoltage": "battery_voltage"})
    return _observation(str(source), item.get("name"), subject_type, recorded_at, location, additional)


def _transform_many(records, transform_one, subject_type, kind) -> List[Dict[str, Any]]:
    observations = []
    skipped = 0
    for record in records or []:
        try:
            observation = transform_one(record, subject_type) if isinstance(record, dict) else None
        except Exception:
            logger.exception("Unexpected error transforming a Telematics Guru %s record", kind)
            observation = None
        if observation is None:
            skipped += 1
        else:
            observations.append(observation)
    if skipped:
        logger.warning(
            "Skipped %s of %s Telematics Guru %s records with no source, position or timestamp",
            skipped, len(records), kind,
        )
    return observations


def transform_assets(assets: List[Dict[str, Any]], subject_type: str) -> List[Dict[str, Any]]:
    return _transform_many(assets, transform_asset, subject_type, "asset")


def transform_tagged_locations(items: List[Dict[str, Any]], subject_type: str) -> List[Dict[str, Any]]:
    return _transform_many(items, transform_tagged_location, subject_type, "tagged location")


def filter_new_observations(
    observations: List[Dict[str, Any]], last_seen: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Drop observations no newer than the last one sent for the same source.

    Both endpoints return each asset's latest position on every call, so an
    asset that has not reported since the previous run would be sent again.
    `last_seen` maps source to the recorded_at (ISO string) last sent.
    """
    fresh = []
    for observation in observations:
        previous = parse_timestamp(last_seen.get(observation["source"]))
        if previous is None or parse_timestamp(observation["recorded_at"]) > previous:
            fresh.append(observation)
    return fresh
