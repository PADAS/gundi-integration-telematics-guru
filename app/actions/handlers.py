import logging
from typing import Awaitable, Callable, List

import stamina
from gundi_core.events import LogLevel
from gundi_core.schemas.v2 import Integration

from app.actions.configurations import (
    AssetReadingPayload,
    PullAssetsConfig,
    PullTaggedLocationsConfig,
    PushReadingActionConfig,
    TelematicsGuruAuthConfig,
    get_auth_config,
)
from app.services.action_scheduler import crontab_schedule
from app.services.activity_logger import activity_logger, log_action_activity
from app.services.client import (
    TRANSIENT_ERRORS,
    TelematicsGuruAuthError,
    TelematicsGuruClient,
)
from app.services.gundi import send_observations_to_gundi
from app.services.state import IntegrationStateManager
from app.services.transformers import (
    filter_new_observations,
    transform_assets,
    transform_tagged_locations,
)
from app.settings.integration import TELEMATICS_GURU_API_BASE_URL

logger = logging.getLogger(__name__)

OBSERVATION_BATCH_SIZE = 200
RETRY_ATTEMPTS = 4
RETRY_WAIT_INITIAL_SECONDS = 2.0
RETRY_WAIT_MAX_SECONDS = 30.0
RETRY_WAIT_JITTER_SECONDS = 2.0

state_manager = IntegrationStateManager()


def _build_client(auth_config: TelematicsGuruAuthConfig) -> TelematicsGuruClient:
    """The only place the Gundi config meets the client: unpack to plain values."""
    return TelematicsGuruClient(
        base_url=(auth_config.base_url or "").strip() or TELEMATICS_GURU_API_BASE_URL,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
        otp=auth_config.otp.get_secret_value() if auth_config.otp else None,
    )


async def _with_retries(call: Callable[[], Awaitable]):
    """Retry a client call on the provider's transient failures only.
    `async for` matters: stamina's plain `for` backs off with time.sleep."""
    async for attempt in stamina.retry_context(
        on=TRANSIENT_ERRORS,
        attempts=RETRY_ATTEMPTS,
        wait_initial=RETRY_WAIT_INITIAL_SECONDS,
        wait_max=RETRY_WAIT_MAX_SECONDS,
        wait_jitter=RETRY_WAIT_JITTER_SECONDS,
    ):
        with attempt:
            return await call()


async def action_auth(integration: Integration, action_config: TelematicsGuruAuthConfig):
    """Check the credentials by asking Telematics Guru for a token."""
    async with _build_client(action_config) as client:
        try:
            await client.test_connection()
        except TelematicsGuruAuthError as e:
            # Wrong credentials are an answer, not a failure of the action.
            return {"valid_credentials": False, "message": str(e)}
    return {"valid_credentials": True}


async def _pull_latest_positions(
    integration: Integration, action_id: str, action_config, fetch, transform,
):
    """Shared flow of the two pull actions: fetch each asset's latest position,
    transform, drop what was already sent, send, and remember what was sent."""
    integration_id = str(integration.id)

    # 1. Credentials
    auth_config = get_auth_config(integration)

    # 2. What was sent before: source -> recorded_at of its last observation
    state = await state_manager.get_state(integration_id=integration_id, action_id=action_id) or {}
    last_seen = state.get("last_seen") or {}

    # 3. Fetch
    try:
        async with _build_client(auth_config) as client:
            records = await _with_retries(lambda: fetch(client, action_config.organisation_id))
    except Exception as e:
        await log_action_activity(
            integration_id=integration_id,
            action_id=action_id,
            level=LogLevel.ERROR,
            title="Failed to fetch data from Telematics Guru",
            data={"error": f"{type(e).__name__}: {e}"},
            config_data=action_config.dict(),
        )
        raise

    # 4. Transform, then keep only positions newer than the last one sent
    observations = transform(records, action_config.subject_type)
    new_observations = filter_new_observations(observations, last_seen)

    # 5. Send, and 6. update the state after each batch so a failure midway
    # does not resend the batches that already went through.
    sent = 0
    for start in range(0, len(new_observations), OBSERVATION_BATCH_SIZE):
        batch: List[dict] = new_observations[start:start + OBSERVATION_BATCH_SIZE]
        await send_observations_to_gundi(observations=batch, integration_id=integration_id)
        last_seen.update({o["source"]: o["recorded_at"] for o in batch})
        await state_manager.set_state(
            integration_id=integration_id, action_id=action_id, state={"last_seen": last_seen},
        )
        sent += len(batch)

    # 7. Summary
    result = {
        "records_fetched": len(records),
        "records_skipped": len(records) - len(observations),
        "observations_unchanged": len(observations) - len(new_observations),
        "observations_sent": sent,
    }
    await log_action_activity(
        integration_id=integration_id,
        action_id=action_id,
        level=LogLevel.INFO,
        title=f"Sent {sent} observations to Gundi",
        data=result,
        config_data=action_config.dict(),
    )
    return result


# TODO: adjust both schedules to how often the trackers report.
@crontab_schedule("*/15 * * * *")
@activity_logger()
async def action_pull_assets(integration: Integration, action_config: PullAssetsConfig):
    """Send the latest position of every asset in the organisation to Gundi."""
    return await _pull_latest_positions(
        integration, "pull_assets", action_config,
        fetch=lambda client, organisation_id: client.get_assets(organisation_id),
        transform=transform_assets,
    )


@crontab_schedule("*/15 * * * *")
@activity_logger()
async def action_pull_tagged_asset_locations(
    integration: Integration, action_config: PullTaggedLocationsConfig
):
    """Send the latest position of every tagged asset in the organisation to Gundi."""
    return await _pull_latest_positions(
        integration, "pull_tagged_asset_locations", action_config,
        fetch=lambda client, organisation_id: client.get_tagged_asset_locations(organisation_id),
        transform=transform_tagged_locations,
    )


@activity_logger()
async def action_push_reading(
    integration: Integration,
    action_config: PushReadingActionConfig,
    data: AssetReadingPayload,
    metadata: dict = None,
):
    """Record an odometer or run-hour reading for an asset in Telematics Guru."""
    # TODO: this takes Telematics Guru's own AssetReading shape. Decide what
    # Gundi sends here (which route and data type) and map from that instead.
    auth_config = get_auth_config(integration)
    payload = data.dict(exclude_none=True)
    async with _build_client(auth_config) as client:
        readings = await _with_retries(lambda: client.capture_reading(data.assetId, payload))
    return {"asset_id": data.assetId, "readings_captured": len(readings) or 1}
