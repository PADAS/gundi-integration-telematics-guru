"""Map Telematics Guru assets to Gundi observations.

Pure functions: no I/O, no Gundi client. The observation carries the same
fields Gundi v1's EzyTrack integration sent, so connections migrated from v1
keep their EarthRanger sources and data. A record that cannot become a valid
observation (no id, no position, no plausible timestamp) is skipped and counted,
never guessed at.
"""
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_SOURCE_TYPE = "tracking-device"
# Copied into `additional` under the same names v1 used
ADDITIONAL_FIELDS = ("speedKmH", "heading", "statusHumanized")

_FRACTION = re.compile(r"\.(\d+)")
# A tracker clock can be wrong (a GPS week rollover, or .NET's 0001-01-01 for
# "never"). A time outside these bounds is skipped: saved as the last time
# sent, a future one would hide every real position until that date.
EARLIEST_TIME = datetime(2000, 1, 1, tzinfo=timezone.utc)
FUTURE_TOLERANCE = timedelta(days=1)


def parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse an API timestamp into an aware UTC datetime, or None.

    Telematics Guru sends `lastConnectedUtc` with no offset and up to 7
    fractional digits (e.g. "2026-12-16T17:15:54.287"); no offset means UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    # datetime.fromisoformat on Python 3.10 takes 3 or 6 fractional digits only
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        # OverflowError: a time near year 1 or 9999 whose offset crosses the edge
        return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _location(lat: Any, lon: Any) -> Optional[Dict[str, float]]:
    lat, lon = _number(lat), _number(lon)
    if lat is None or lon is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    if lat == 0 and lon == 0:
        return None  # "no fix yet" on most trackers
    return {"lat": lat, "lon": lon}


def _text(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    return text or None


def _plausible(recorded_at: Optional[datetime], now: datetime) -> bool:
    return recorded_at is not None and EARLIEST_TIME <= recorded_at <= now + FUTURE_TOLERANCE


def transform_asset(
    asset: Dict[str, Any], subject_type: str, now: Optional[datetime] = None
) -> Optional[Dict[str, Any]]:
    """One asset (GET /v1/organisation/{id}/asset) to one observation, or None."""
    source = _text(asset.get("id"))
    location = _location(asset.get("lastLatitude"), asset.get("lastLongitude"))
    recorded_at = parse_timestamp(asset.get("lastConnectedUtc"))
    if source is None or location is None or not _plausible(recorded_at, now or datetime.now(timezone.utc)):
        return None
    return {
        # The asset id never changes, as in v1 (its device_id)
        "source": source,
        "source_name": _text(asset.get("name")) or source,
        # v1 sent the asset type id as the source type
        "type": _text(asset.get("assetTypeId")) or DEFAULT_SOURCE_TYPE,
        "subject_type": subject_type,
        "recorded_at": recorded_at.isoformat(),
        "location": location,
        "additional": {k: asset[k] for k in ADDITIONAL_FIELDS if asset.get(k) is not None},
    }


def transform_assets(
    assets: List[Any], subject_type: str, now: Optional[datetime] = None
) -> Tuple[List[Dict[str, Any]], int]:
    """Observations for the assets that have a usable position, and how many were skipped."""
    now = now or datetime.now(timezone.utc)
    observations = []
    skipped = 0
    for asset in assets or []:
        observation = transform_asset(asset, subject_type, now) if isinstance(asset, dict) else None
        if observation is None:
            skipped += 1
        else:
            observations.append(observation)
    return observations, skipped


def filter_new_observations(
    observations: List[Dict[str, Any]], last_seen: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Drop observations no newer than the last one sent for the same source.

    The asset list gives each asset's latest position on every call, so an
    asset that has not reported since the previous run would be sent again.
    `last_seen` maps source to the recorded_at (ISO string) last sent. When
    the same source shows up twice (an asset in two organisations), the newer
    position is kept once.
    """
    newest: Dict[str, Dict[str, Any]] = {}
    for observation in observations:
        source = observation["source"]
        recorded_at = parse_timestamp(observation["recorded_at"])
        previous = parse_timestamp(last_seen.get(source))
        if previous is not None and recorded_at <= previous:
            continue
        kept = newest.get(source)
        if kept is None or recorded_at > parse_timestamp(kept["recorded_at"]):
            newest[source] = observation
    return sorted(newest.values(), key=lambda o: o["recorded_at"])
