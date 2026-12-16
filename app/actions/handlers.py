import asyncio
import logging
from typing import Dict, List, Optional

import stamina
from gundi_core.events import LogLevel
from gundi_core.schemas.v2 import Integration

from app import settings
from app.actions.client import (
    TRANSIENT_ERRORS,
    TelematicsGuruAPIError,
    TelematicsGuruAuthError,
    TelematicsGuruBadResponseError,
    TelematicsGuruClient,
    TelematicsGuruConnectionError,
    TelematicsGuruError,
    TelematicsGuruInvalidAddressError,
    TelematicsGuruRateLimitError,
    TelematicsGuruServerError,
)
from app.actions.configurations import PullAssetsConfig, TelematicsGuruAuthConfig, get_auth_config
from app.actions.core import action_description, action_title
from app.actions.transformers import filter_new_observations, transform_assets
from app.services.action_scheduler import crontab_schedule
from app.services.activity_logger import activity_logger, log_action_activity
from app.services.errors import (
    IntegrationAuthError,
    IntegrationBadResponseError,
    IntegrationConfigurationError,
    IntegrationConnectionError,
    IntegrationError,
    IntegrationRateLimitError,
)
from app.services.gundi import send_observations_to_gundi
from app.services.state import IntegrationStateManager

logger = logging.getLogger(__name__)

PULL_ASSETS_ACTION_ID = "pull_assets"
OBSERVATION_BATCH_SIZE = 200
RETRY_ATTEMPTS = 3
RETRY_WAIT_INITIAL_SECONDS = 2.0
RETRY_WAIT_MAX_SECONDS = 15.0
RETRY_WAIT_JITTER_SECONDS = 1.0
# Organisations are read a few at a time, so one slow one doesn't hold the rest
ORGANISATION_CONCURRENCY = 4
# State keys (source ids) next to the default one, which holds last_seen
RUN_LOCK_SOURCE_ID = "run-lock"
WARNING_SOURCE_ID = "warned-organisations"
# A warning about the same organisations is logged at most this often
WARN_EVERY_SECONDS = 24 * 3600
# The sign-in check answers someone waiting in the portal: one quick try, no retries
AUTH_CHECK_TIMEOUT_SECONDS = 10.0

state_manager = IntegrationStateManager()


def _build_client(auth_config: TelematicsGuruAuthConfig, **kwargs) -> TelematicsGuruClient:
    """The only place the Gundi config meets the client: unpack to plain values."""
    return TelematicsGuruClient(
        base_url=auth_config.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
        **kwargs,
    )


async def _with_retries(call):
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


def _as_integration_error(error: TelematicsGuruError) -> IntegrationError:
    """The template's error type for a client error, so the portal shows the
    right category and Pub/Sub retries only what may pass."""
    if isinstance(error, TelematicsGuruInvalidAddressError):
        return IntegrationConfigurationError(str(error))
    if isinstance(error, TelematicsGuruAuthError):
        return IntegrationAuthError(str(error))
    if isinstance(error, TelematicsGuruRateLimitError):
        return IntegrationRateLimitError(str(error), status_code=429)
    if isinstance(error, TelematicsGuruServerError) and error.status_code in (502, 503, 504):
        # The service is down or unreachable behind its gateway
        return IntegrationConnectionError(str(error), status_code=error.status_code)
    if isinstance(error, TelematicsGuruServerError):
        return IntegrationBadResponseError(str(error), status_code=error.status_code)
    if isinstance(error, TelematicsGuruConnectionError):
        return IntegrationConnectionError(str(error))
    if isinstance(error, TelematicsGuruAPIError):
        return IntegrationBadResponseError(str(error), status_code=error.status_code)
    if isinstance(error, TelematicsGuruBadResponseError):
        return IntegrationBadResponseError(str(error))
    return IntegrationError(str(error))


# Sign-in check

@action_title("Check Telematics Guru sign-in")
@action_description(
    "Signs in to Telematics Guru with the username and password and lists the organisations the account can see."
)
async def action_auth(integration: Integration, action_config: TelematicsGuruAuthConfig):
    """Check the credentials for the portal's connection test. Writes nothing.

    Wrong credentials or a wrong address are an answer (valid_credentials is
    false). Telematics Guru being down or not answering is not: the action
    fails with that reason, so the portal doesn't call good credentials bad.
    """
    try:
        client = _build_client(action_config, timeout=AUTH_CHECK_TIMEOUT_SECONDS)
    except TelematicsGuruInvalidAddressError as e:
        return {"valid_credentials": False, "error": str(e)}
    async with client:
        try:
            # One deadline for the whole check: the HTTP timeout applies to each step
            return await asyncio.wait_for(_check_sign_in(client), timeout=AUTH_CHECK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as e:
            raise IntegrationConnectionError("Telematics Guru didn't answer in time.") from e
        except TelematicsGuruError as e:
            raise _as_integration_error(e) from e


async def _check_sign_in(client: TelematicsGuruClient) -> dict:
    try:
        await client.authenticate()
    except TelematicsGuruAuthError as e:
        return {"valid_credentials": False, "error": str(e)}
    try:
        organisations = await client.get_organisations()
    except TelematicsGuruAuthError as e:
        # The sign-in worked; Telematics Guru then refused its own token. No
        # 401 on the error: the portal would read that as a wrong password.
        raise IntegrationBadResponseError(str(e)) from e
    return {
        "valid_credentials": True,
        "organisations": [
            {"id": org.get("id"), "name": org.get("name")} for org in organisations if org.get("id") is not None
        ],
    }


# Vehicle positions

def _saved_last_seen(state) -> Dict[str, str]:
    """last_seen from saved state, ignoring anything that isn't source -> time."""
    last_seen = state.get("last_seen") if isinstance(state, dict) else None
    if not isinstance(last_seen, dict):
        return {}
    return {str(k): v for k, v in last_seen.items() if isinstance(v, str)}


async def _organisation_ids(client: TelematicsGuruClient, config: PullAssetsConfig) -> List[int]:
    if config.organisation_ids:
        return list(config.organisation_ids)
    organisations = await _with_retries(client.get_organisations)
    ids = []
    for org in organisations:
        org_id = org.get("id")
        if isinstance(org_id, int) and not isinstance(org_id, bool) and org_id not in ids:
            ids.append(org_id)
    return ids


async def _fetch_assets(client: TelematicsGuruClient, organisation_ids: List[int]):
    """Assets from every organisation. One organisation failing, even on a
    token refused midway, doesn't stop or discard the others."""
    semaphore = asyncio.Semaphore(ORGANISATION_CONCURRENCY)

    async def one(org_id):
        async with semaphore:
            try:
                return org_id, await _with_retries(lambda: client.get_assets(org_id)), None
            except TelematicsGuruError as e:
                return org_id, [], e

    # Sign in once before fanning out, so the organisations share the token
    await _with_retries(client.authenticate)
    # return_exceptions: every read finishes before the client closes, even if one hits a bug
    results = await asyncio.gather(*(one(org_id) for org_id in organisation_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    assets, failures = [], {}
    for org_id, org_assets, error in results:
        if error is None:
            assets.extend(org_assets)
        else:
            failures[org_id] = error
    return assets, failures


def _is_hidden_organisation(error: TelematicsGuruError) -> bool:
    """Telematics Guru answers 403 "No access." (or 404) for an organisation the account can't see."""
    return isinstance(error, TelematicsGuruAPIError) and error.status_code in (403, 404)


def _failure_reason(error: TelematicsGuruError) -> str:
    if _is_hidden_organisation(error):
        return "the account can't see that organisation"
    return str(error).rstrip(".")


def _main_failure(failures: Dict[int, TelematicsGuruError]):
    """The failure that fails the run: one that may pass on a retry first,
    then a refused sign-in, then the first one."""
    for kinds in (TRANSIENT_ERRORS, (TelematicsGuruAuthError,)):
        for org_id, error in failures.items():
            if isinstance(error, kinds):
                return org_id, error
    return next(iter(failures.items()))


def _organisation_error(org_id: int, error: TelematicsGuruError) -> IntegrationError:
    if _is_hidden_organisation(error):
        return IntegrationConfigurationError(
            f"Telematics Guru didn't send vehicles for organisation {org_id} because {_failure_reason(error)}.",
            status_code=error.status_code,
        )
    return _as_integration_error(error)


async def _warn_about_failures(integration_id: str, failures: Dict[int, TelematicsGuruError], total: int):
    """Log the organisations that failed, at most once a day for the same set,
    so a run every few minutes doesn't fill the activity log."""
    warned_key = f"{WARNING_SOURCE_ID}-{'-'.join(str(org_id) for org_id in sorted(failures))}"
    try:
        due = await state_manager.set_if_absent(
            integration_id, PULL_ASSETS_ACTION_ID, ttl_seconds=WARN_EVERY_SECONDS, source_id=warned_key,
        )
    except Exception:
        logger.exception("Couldn't check when integration %s last warned about organisations; warning now.",
                         integration_id)
        due = True
    if not due:
        return
    reasons = {str(org_id): _failure_reason(error) for org_id, error in failures.items()}
    if len(failures) == 1:
        [(org_id, reason)] = reasons.items()
        title = f"Telematics Guru didn't send vehicles for organisation {org_id} because {reason}"
    else:
        title = (f"Telematics Guru didn't send vehicles for {len(failures)} of {total} organisations; "
                 "the other organisations' vehicles were sent")
    logger.warning("%s (integration %s)", title, integration_id)
    try:
        await log_action_activity(
            integration_id=integration_id,
            action_id=PULL_ASSETS_ACTION_ID,
            level=LogLevel.WARNING,
            title=title,
            data={"organisations": reasons, "logged": "at most once a day while it keeps happening"},
        )
    except Exception:
        # The warning is in the log above; failing to publish it must not fail the run
        logger.exception("Couldn't publish a warning to the activity log (integration %s)", integration_id)


async def _pull_assets(integration_id: str, auth_config: TelematicsGuruAuthConfig, config: PullAssetsConfig):
    try:
        client = _build_client(auth_config)
    except TelematicsGuruInvalidAddressError as e:
        raise _as_integration_error(e) from e
    async with client:
        try:
            organisation_ids = await _organisation_ids(client, config)
            if not organisation_ids:
                raise IntegrationConfigurationError(
                    "The Telematics Guru account can't see any organisation, so there were no vehicles to get."
                )
            assets, failures = await _fetch_assets(client, organisation_ids)
        except TelematicsGuruError as e:
            raise _as_integration_error(e) from e

    if failures and len(failures) == len(organisation_ids):
        # Nothing came through: fail the run with the reason, so it's retried and shows as an error
        org_id, error = _main_failure(failures)
        run_error = _organisation_error(org_id, error)
        if len(failures) > 1:
            # Same category and HTTP code as the organisation's own error
            run_error = type(run_error)(
                f"Telematics Guru didn't send vehicles for any of the {len(failures)} organisations. "
                f"Organisation {org_id}: {_failure_reason(error)}.",
                status_code=run_error.status_code,
            )
        raise run_error from error

    observations, skipped = transform_assets(assets, config.subject_type)
    state = await state_manager.get_state(integration_id=integration_id, action_id=PULL_ASSETS_ACTION_ID)
    last_seen = _saved_last_seen(state)
    if not failures:
        # Forget vehicles no longer in the account. Only after a full read: an
        # organisation that failed this time still has its vehicles.
        current = {o["source"] for o in observations} | {str(a.get("id")) for a in assets if isinstance(a, dict)}
        last_seen = {source: time for source, time in last_seen.items() if source in current}
    new_observations = filter_new_observations(observations, last_seen)

    # Save after each batch so a failure midway doesn't resend what went through
    sent = 0
    for start in range(0, len(new_observations), OBSERVATION_BATCH_SIZE):
        batch = new_observations[start:start + OBSERVATION_BATCH_SIZE]
        await send_observations_to_gundi(observations=batch, integration_id=integration_id)
        last_seen.update({o["source"]: o["recorded_at"] for o in batch})
        await state_manager.set_state(
            integration_id=integration_id, action_id=PULL_ASSETS_ACTION_ID, state={"last_seen": last_seen},
        )
        sent += len(batch)

    if failures:
        await _warn_about_failures(integration_id, failures, len(organisation_ids))

    return {
        "organisations": len(organisation_ids),
        "organisations_failed": sorted(failures),
        "vehicles": len(assets),
        "vehicles_without_position": skipped,
        "positions_unchanged": len(observations) - len(new_observations),
        "observations_sent": sent,
    }


@action_title("Get vehicle positions")
@action_description(
    "Every 2 minutes, gets each vehicle's latest position from Telematics Guru and sends the ones that changed "
    "to Gundi."
)
@crontab_schedule("*/2 * * * *")
# on_error=False: the runner already logs a failed run once
@activity_logger(on_start=False, on_error=False)
async def action_pull_assets(integration: Integration, action_config: PullAssetsConfig):
    """Send the latest position of every vehicle in the chosen organisations to Gundi, as Gundi v1 did."""
    integration_id = str(integration.id)
    auth_config = get_auth_config(integration)
    # Runs every 2 minutes: if the previous one is still going, let it finish
    lock_ttl = settings.MAX_ACTION_EXECUTION_TIME + 60
    if not await state_manager.set_if_absent(
        integration_id, PULL_ASSETS_ACTION_ID, ttl_seconds=lock_ttl, source_id=RUN_LOCK_SOURCE_ID,
    ):
        logger.info("A previous run for integration %s is still going; skipping this one.", integration_id)
        return {"skipped": "The previous run was still going."}
    try:
        return await _pull_assets(integration_id, auth_config, action_config)
    finally:
        try:
            await state_manager.delete_state(integration_id, PULL_ASSETS_ACTION_ID, source_id=RUN_LOCK_SOURCE_ID)
        except Exception:
            logger.exception("Couldn't release the run lock for integration %s; it expires on its own.",
                             integration_id)
