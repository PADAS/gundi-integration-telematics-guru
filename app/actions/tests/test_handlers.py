from unittest.mock import AsyncMock, MagicMock

import pytest

from app.actions import handlers
from app.actions.configurations import (
    AssetReadingPayload,
    PullAssetsConfig,
    PullTaggedLocationsConfig,
    PushReadingActionConfig,
    TelematicsGuruAuthConfig,
)
from app.services.client import (
    TelematicsGuruAPIError,
    TelematicsGuruAuthError,
    TelematicsGuruServerError,
)
from app.services.errors import ConfigurationNotFound

INTEGRATION_ID = "779ff3ab-5589-4f4c-9e0a-ae8d6c9edff0"
AUTH_DATA = {"username": "ranger", "password": "s3cret"}


def asset(code, connected="2026-02-20T10:15:30Z", **extra):
    return {
        "id": 1, "code": code, "name": f"Vehicle {code}",
        "lastLatitude": -1.29, "lastLongitude": 36.82, "lastConnectedUtc": connected, **extra,
    }


@pytest.fixture(autouse=True)
def no_retry_waits(mocker):
    mocker.patch.object(handlers, "RETRY_ATTEMPTS", 2)
    mocker.patch.object(handlers, "RETRY_WAIT_INITIAL_SECONDS", 0)
    mocker.patch.object(handlers, "RETRY_WAIT_MAX_SECONDS", 0)
    mocker.patch.object(handlers, "RETRY_WAIT_JITTER_SECONDS", 0)


@pytest.fixture
def integration():
    auth = MagicMock()
    auth.action.value = "auth"
    auth.data = AUTH_DATA
    integration = MagicMock()
    integration.id = INTEGRATION_ID
    integration.configurations = [auth]
    return integration


@pytest.fixture
def client(mocker):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.test_connection = AsyncMock()
    client.get_assets = AsyncMock(return_value=[])
    client.get_tagged_asset_locations = AsyncMock(return_value=[])
    client.capture_reading = AsyncMock(return_value=[{"assetId": 9}])
    client.cls = mocker.patch.object(handlers, "TelematicsGuruClient", return_value=client)
    return client


@pytest.fixture
def state(mocker):
    stored = {}

    async def get_state(integration_id, action_id, source_id="no-source"):
        return dict(stored.get(action_id, {}))

    async def set_state(integration_id, action_id, state, source_id="no-source"):
        stored[action_id] = {"last_seen": dict(state["last_seen"])}

    mocker.patch.object(handlers.state_manager, "get_state", side_effect=get_state)
    mocker.patch.object(handlers.state_manager, "set_state", side_effect=set_state)
    return stored


@pytest.fixture
def send(mocker):
    return mocker.patch.object(handlers, "send_observations_to_gundi", new_callable=AsyncMock)


@pytest.fixture(autouse=True)
def activity(mocker):
    mocker.patch("app.services.activity_logger.publish_event", new_callable=AsyncMock)
    return mocker.patch.object(handlers, "log_action_activity", new_callable=AsyncMock)


@pytest.mark.asyncio
async def test_auth_reports_valid_credentials(integration, client):
    config = TelematicsGuruAuthConfig(**AUTH_DATA, base_url=" https://api-apac01.telematics.guru ")
    assert await handlers.action_auth(integration=integration, action_config=config) == {"valid_credentials": True}
    client.cls.assert_called_once_with(
        base_url="https://api-apac01.telematics.guru", username="ranger", password="s3cret", otp=None,
    )


@pytest.mark.asyncio
async def test_auth_uses_default_base_url_and_passes_otp(integration, client):
    config = TelematicsGuruAuthConfig(**AUTH_DATA, otp="123456")
    await handlers.action_auth(integration=integration, action_config=config)
    kwargs = client.cls.call_args.kwargs
    assert kwargs["base_url"] == handlers.TELEMATICS_GURU_API_BASE_URL
    assert kwargs["otp"] == "123456"


@pytest.mark.asyncio
async def test_auth_reports_rejected_credentials_without_raising(integration, client):
    client.test_connection.side_effect = TelematicsGuruAuthError("POST /v1/user/authenticate returned HTTP 401")
    result = await handlers.action_auth(
        integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA),
    )
    assert result["valid_credentials"] is False
    assert "401" in result["message"]


@pytest.mark.asyncio
async def test_auth_raises_when_the_api_is_down(integration, client):
    client.test_connection.side_effect = TelematicsGuruServerError("HTTP 503")
    with pytest.raises(TelematicsGuruServerError):
        await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))


@pytest.mark.asyncio
async def test_pull_assets_sends_observations_and_stores_state(integration, client, state, send):
    client.get_assets.return_value = [asset("TG-1"), asset("TG-2"), asset("TG-3", lastLatitude=None)]
    result = await handlers.action_pull_assets(
        integration=integration, action_config=PullAssetsConfig(organisation_id=7, subject_type=" Vehicle "),
    )
    client.get_assets.assert_awaited_once_with(7)
    send.assert_awaited_once()
    sent = send.await_args.kwargs
    assert sent["integration_id"] == INTEGRATION_ID
    assert [o["source"] for o in sent["observations"]] == ["TG-1", "TG-2"]
    assert {o["subject_type"] for o in sent["observations"]} == {"vehicle"}
    assert result == {
        "records_fetched": 3, "records_skipped": 1, "observations_unchanged": 0, "observations_sent": 2,
    }
    assert state["pull_assets"]["last_seen"] == {
        "TG-1": "2026-02-20T10:15:30+00:00", "TG-2": "2026-02-20T10:15:30+00:00",
    }


@pytest.mark.asyncio
async def test_pull_assets_does_not_resend_unchanged_positions(integration, client, state, send):
    config = PullAssetsConfig(organisation_id=7)
    client.get_assets.return_value = [asset("TG-1"), asset("TG-2")]
    await handlers.action_pull_assets(integration=integration, action_config=config)
    send.reset_mock()

    client.get_assets.return_value = [asset("TG-1"), asset("TG-2", connected="2026-02-20T10:30:00Z")]
    result = await handlers.action_pull_assets(integration=integration, action_config=config)

    assert [o["source"] for o in send.await_args.kwargs["observations"]] == ["TG-2"]
    assert result["observations_unchanged"] == 1
    assert result["observations_sent"] == 1


@pytest.mark.asyncio
async def test_pull_assets_sends_nothing_when_nothing_changed(integration, client, state, send):
    config = PullAssetsConfig(organisation_id=7)
    client.get_assets.return_value = [asset("TG-1")]
    await handlers.action_pull_assets(integration=integration, action_config=config)
    send.reset_mock()
    result = await handlers.action_pull_assets(integration=integration, action_config=config)
    send.assert_not_awaited()
    assert result["observations_sent"] == 0


@pytest.mark.asyncio
async def test_pull_assets_sends_in_batches_and_keeps_state_of_sent_batches(
    integration, client, state, send, mocker,
):
    mocker.patch.object(handlers, "OBSERVATION_BATCH_SIZE", 2)
    client.get_assets.return_value = [asset(f"TG-{i}") for i in range(5)]
    send.side_effect = [None, RuntimeError("gundi unavailable")]
    with pytest.raises(RuntimeError):
        await handlers.action_pull_assets(integration=integration, action_config=PullAssetsConfig(organisation_id=7))
    assert send.await_count == 2
    assert set(state["pull_assets"]["last_seen"]) == {"TG-0", "TG-1"}


@pytest.mark.asyncio
async def test_pull_assets_retries_transient_errors(integration, client, state, send):
    client.get_assets.side_effect = [TelematicsGuruServerError("HTTP 502"), [asset("TG-1")]]
    result = await handlers.action_pull_assets(
        integration=integration, action_config=PullAssetsConfig(organisation_id=7),
    )
    assert client.get_assets.await_count == 2
    assert result["observations_sent"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    TelematicsGuruAuthError("HTTP 401"), TelematicsGuruAPIError("HTTP 404", status_code=404),
])
async def test_pull_assets_logs_and_raises_permanent_errors_without_retrying(
    integration, client, state, send, activity, error,
):
    client.get_assets.side_effect = error
    with pytest.raises(type(error)):
        await handlers.action_pull_assets(integration=integration, action_config=PullAssetsConfig(organisation_id=7))
    assert client.get_assets.await_count == 1
    send.assert_not_awaited()
    logged = activity.await_args.kwargs
    assert logged["level"] == handlers.LogLevel.ERROR
    assert logged["action_id"] == "pull_assets"
    assert "s3cret" not in str(logged)


@pytest.mark.asyncio
async def test_pull_assets_fails_clearly_without_auth_configuration(integration, client, state, send):
    integration.configurations = []
    with pytest.raises(ConfigurationNotFound):
        await handlers.action_pull_assets(integration=integration, action_config=PullAssetsConfig(organisation_id=7))


@pytest.mark.asyncio
async def test_pull_tagged_asset_locations_uses_its_own_endpoint_and_state(integration, client, state, send):
    client.get_tagged_asset_locations.return_value = [{
        "assetId": 555, "name": "Generator tag", "latitude": -2.5, "longitude": 37.25,
        "lastConnected": "2026-02-20T10:15:30Z", "batteryVoltage": 3.1,
    }]
    result = await handlers.action_pull_tagged_asset_locations(
        integration=integration, action_config=PullTaggedLocationsConfig(organisation_id=7, subject_type="asset"),
    )
    client.get_tagged_asset_locations.assert_awaited_once_with(7)
    client.get_assets.assert_not_awaited()
    [observation] = send.await_args.kwargs["observations"]
    assert observation["source"] == "555"
    assert observation["additional"] == {"battery_voltage": 3.1}
    assert result["observations_sent"] == 1
    assert list(state) == ["pull_tagged_asset_locations"]


@pytest.mark.asyncio
async def test_push_reading_captures_the_reading(integration, client):
    data = AssetReadingPayload(assetId=9, timeUtc="2026-02-20T10:00:00Z", odometerReadingMeters=1500)
    result = await handlers.action_push_reading(
        integration=integration, action_config=PushReadingActionConfig(), data=data, metadata={},
    )
    client.capture_reading.assert_awaited_once_with(
        9, {"assetId": 9, "timeUtc": "2026-02-20T10:00:00Z", "odometerReadingMeters": 1500},
    )
    assert result == {"asset_id": 9, "readings_captured": 1}


def test_pull_config_rejects_blank_subject_type():
    with pytest.raises(ValueError):
        PullAssetsConfig(organisation_id=7, subject_type="  ")


def test_auth_config_hides_secrets():
    config = TelematicsGuruAuthConfig(**AUTH_DATA, otp="123456")
    assert "s3cret" not in repr(config)
    assert "123456" not in repr(config)
