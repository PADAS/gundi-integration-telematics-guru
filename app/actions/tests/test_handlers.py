import asyncio
from unittest.mock import AsyncMock, MagicMock

import pydantic
import pytest

from app.actions import handlers
from app.actions.client import (
    TelematicsGuruAPIError,
    TelematicsGuruAuthError,
    TelematicsGuruBadResponseError,
    TelematicsGuruConnectionError,
    TelematicsGuruServerError,
)
from app.actions.configurations import PullAssetsConfig, TelematicsGuruAuthConfig
from app.services.errors import (
    ConfigurationNotFound,
    IntegrationAuthError,
    IntegrationBadResponseError,
    IntegrationConfigurationError,
    IntegrationConnectionError,
)

INTEGRATION_ID = "779ff3ab-5589-4f4c-9e0a-ae8d6c9edff0"
AUTH_DATA = {"username": "ranger", "password": "s3cret"}


def asset(asset_id, connected="2026-12-16T17:15:54", **extra):
    return {
        "id": asset_id, "name": f"Vehicle {asset_id}", "assetTypeId": 6,
        "lastLatitude": -16.1, "lastLongitude": 29.9, "lastConnectedUtc": connected, **extra,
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
    client.authenticate = AsyncMock(return_value="token")
    client.get_organisations = AsyncMock(return_value=[{"id": 10, "name": "Org A"}])
    client.get_assets = AsyncMock(return_value=[])
    client.cls = mocker.patch.object(handlers, "TelematicsGuruClient", return_value=client)
    return client


@pytest.fixture
def state(mocker):
    stored = {}

    async def get_state(integration_id, action_id, source_id="no-source"):
        return dict(stored.get(source_id, {}))

    async def set_state(integration_id, action_id, state, source_id="no-source"):
        stored[source_id] = {"last_seen": dict(state["last_seen"])}

    async def set_if_absent(integration_id, action_id, *, ttl_seconds, source_id="no-source"):
        if source_id in stored:
            return False
        stored[source_id] = {"ttl": ttl_seconds}
        return True

    async def delete_state(integration_id, action_id, source_id="no-source"):
        stored.pop(source_id, None)

    for name, func in [("get_state", get_state), ("set_state", set_state),
                       ("set_if_absent", set_if_absent), ("delete_state", delete_state)]:
        mocker.patch.object(handlers.state_manager, name, side_effect=func)
    return stored


@pytest.fixture
def send(mocker):
    return mocker.patch.object(handlers, "send_observations_to_gundi", new_callable=AsyncMock)


@pytest.fixture(autouse=True)
def activity(mocker):
    publish = mocker.patch("app.services.activity_logger.publish_event", new_callable=AsyncMock)
    log = mocker.patch.object(handlers, "log_action_activity", new_callable=AsyncMock)
    log.publish = publish
    return log


async def pull(integration, **config):
    return await handlers.action_pull_assets(integration=integration, action_config=PullAssetsConfig(**config))


# Configuration

def test_auth_config_defaults_and_trims():
    config = TelematicsGuruAuthConfig(username="  ranger ", password="s3cret", base_url="  ")
    assert config.username == "ranger"
    assert config.base_url == "https://api-emea04.telematics.guru"


@pytest.mark.parametrize("data", [
    {"username": " ", "password": "s3cret"},
    {"username": "ranger", "password": ""},
])
def test_auth_config_refuses_blank_credentials(data):
    with pytest.raises(pydantic.ValidationError):
        TelematicsGuruAuthConfig(**data)


def test_password_is_masked():
    assert "s3cret" not in repr(TelematicsGuruAuthConfig(**AUTH_DATA))
    assert TelematicsGuruAuthConfig.schema()["properties"]["password"]["writeOnly"] is True


@pytest.mark.parametrize("value,expected", [
    (None, "truck"), ("", "truck"), ("  ", "truck"), (" Car ", "car"),
])
def test_subject_subtype_is_optional_and_lowercase(value, expected):
    assert PullAssetsConfig(subject_type=value).subject_type == expected


@pytest.mark.parametrize("value,expected", [
    (None, None), ([], None), ("", None), ([4317, "5278", 4317], [4317, 5278]), (4317, [4317]),
])
def test_organisation_ids_are_optional_and_unique(value, expected):
    assert PullAssetsConfig(organisation_ids=value).organisation_ids == expected


@pytest.mark.parametrize("value", [["abc"], [0], [-3], [True]])
def test_organisation_ids_must_be_positive_numbers(value):
    with pytest.raises(pydantic.ValidationError):
        PullAssetsConfig(organisation_ids=value)


def test_earlier_single_organisation_setting_keeps_its_scope():
    assert PullAssetsConfig(organisation_id=4317).organisation_ids == [4317]
    # An earlier 0 is refused, never read as "every organisation"
    with pytest.raises(pydantic.ValidationError):
        PullAssetsConfig(organisation_id=0)
    # Saved from the portal, even empty, the new field wins
    assert PullAssetsConfig(organisation_id=4317, organisation_ids=[]).organisation_ids is None
    assert PullAssetsConfig(organisation_id=4317, organisation_ids=[5]).organisation_ids == [5]


@pytest.mark.parametrize("value", [{}, {"10": True}])
def test_organisation_ids_refuse_other_shapes(value):
    with pytest.raises(pydantic.ValidationError):
        PullAssetsConfig(organisation_ids=value)


def test_every_field_and_action_has_a_description():
    for model in (TelematicsGuruAuthConfig, PullAssetsConfig):
        for name, prop in model.schema()["properties"].items():
            assert prop.get("description"), f"{model.__name__}.{name}"
    for func in (handlers.action_auth, handlers.action_pull_assets):
        assert func.action_title and func.action_description


# Sign-in check

@pytest.mark.asyncio
async def test_auth_reports_valid_credentials_and_organisations(integration, client):
    config = TelematicsGuruAuthConfig(**AUTH_DATA, base_url="https://api-emea03.telematics.guru")
    result = await handlers.action_auth(integration=integration, action_config=config)
    assert result == {"valid_credentials": True, "organisations": [{"id": 10, "name": "Org A"}]}
    client.cls.assert_called_once_with(
        base_url="https://api-emea03.telematics.guru", username="ranger", password="s3cret", timeout=10.0,
    )


@pytest.mark.asyncio
async def test_auth_reports_invalid_credentials(integration, client):
    client.authenticate.side_effect = TelematicsGuruAuthError("Invalid login credentials.")
    result = await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))
    assert result == {"valid_credentials": False, "error": "Invalid login credentials."}


@pytest.mark.asyncio
async def test_auth_does_not_call_accepted_credentials_invalid_when_the_token_is_then_refused(integration, client):
    client.get_organisations.side_effect = TelematicsGuruAuthError("Telematics Guru didn't accept the sign-in token.")
    with pytest.raises(IntegrationBadResponseError) as excinfo:
        await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))
    # The portal's connection test must not read it as a wrong password
    from app.services.action_runner import _ephemeral_status_for
    assert _ephemeral_status_for(excinfo.value, fallback=500) == 500


@pytest.mark.asyncio
async def test_auth_has_one_deadline_for_the_whole_check(integration, client, mocker):
    mocker.patch.object(handlers, "AUTH_CHECK_TIMEOUT_SECONDS", 0.05)

    async def slow():
        await asyncio.sleep(0.04)
        return "token"

    async def slow_organisations():
        await asyncio.sleep(0.04)
        return [{"id": 1}]

    client.authenticate.side_effect = slow
    client.get_organisations.side_effect = slow_organisations
    with pytest.raises(IntegrationConnectionError, match="in time"):
        await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))


@pytest.mark.asyncio
async def test_auth_reports_an_address_that_is_not_telematics_guru(integration):
    config = TelematicsGuruAuthConfig(**AUTH_DATA, base_url="https://evil.example.com")
    result = await handlers.action_auth(integration=integration, action_config=config)
    assert result["valid_credentials"] is False
    assert "telematics.guru" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (TelematicsGuruServerError("down", status_code=503), IntegrationConnectionError),
    (TelematicsGuruServerError("broken", status_code=500), IntegrationBadResponseError),
    (TelematicsGuruConnectionError("no answer"), IntegrationConnectionError),
    (TelematicsGuruBadResponseError("html"), IntegrationBadResponseError),
])
async def test_auth_fails_instead_of_calling_credentials_invalid_when_the_service_is_down(
    integration, client, error, expected
):
    client.get_organisations.side_effect = error
    with pytest.raises(expected):
        await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))


@pytest.mark.asyncio
async def test_auth_answers_quickly_without_retrying(integration, client):
    client.get_organisations.side_effect = [TelematicsGuruServerError("down", status_code=503), [{"id": 1}]]
    with pytest.raises(IntegrationConnectionError) as excinfo:
        await handlers.action_auth(integration=integration, action_config=TelematicsGuruAuthConfig(**AUTH_DATA))
    assert excinfo.value.status_code == 503
    assert client.get_organisations.await_count == 1


@pytest.mark.asyncio
async def test_auth_error_message_is_the_api_reason_only(integration, client):
    error = handlers._as_integration_error(TelematicsGuruAuthError("Invalid login credentials."))
    assert isinstance(error, IntegrationAuthError)
    assert str(error) == "Invalid login credentials."


# Vehicle positions

@pytest.mark.asyncio
async def test_pull_sends_observations_and_remembers_them(integration, client, state, send, activity):
    client.get_assets.return_value = [asset(1), asset(2), asset(3, lastLatitude=None)]
    result = await pull(integration, organisation_ids=[10])
    assert result == {
        "organisations": 1, "organisations_failed": [], "vehicles": 3, "vehicles_without_position": 1,
        "positions_unchanged": 0, "observations_sent": 2,
    }
    sent = send.await_args.kwargs
    assert sent["integration_id"] == INTEGRATION_ID
    assert [o["source"] for o in sent["observations"]] == ["1", "2"]
    assert sent["observations"][0]["subject_type"] == "truck"
    assert set(state["no-source"]["last_seen"]) == {"1", "2"}
    assert "run-lock" not in state
    activity.assert_not_awaited()  # nothing to warn about: the completion event is the only log


@pytest.mark.asyncio
async def test_pull_only_logs_completion(integration, client, state, send, activity):
    await pull(integration, organisation_ids=[10])
    events = [call.kwargs["event"].__class__.__name__ for call in activity.publish.await_args_list]
    assert events == ["IntegrationActionComplete"]


@pytest.mark.asyncio
async def test_pull_does_not_resend_unchanged_positions(integration, client, state, send):
    client.get_assets.return_value = [asset(1), asset(2)]
    await pull(integration, organisation_ids=[10])
    send.reset_mock()
    client.get_assets.return_value = [asset(1), asset(2, connected="2026-12-16T17:30:00")]
    result = await pull(integration, organisation_ids=[10])
    assert [o["source"] for o in send.await_args.kwargs["observations"]] == ["2"]
    assert result["positions_unchanged"] == 1


@pytest.mark.asyncio
async def test_pull_forgets_vehicles_no_longer_in_the_account(integration, client, state, send):
    client.get_assets.return_value = [asset(1), asset(2)]
    await pull(integration, organisation_ids=[10])
    client.get_assets.return_value = [asset(1), asset(3)]
    await pull(integration, organisation_ids=[10])
    assert set(state["no-source"]["last_seen"]) == {"1", "3"}


@pytest.mark.asyncio
async def test_pull_keeps_vehicles_of_an_organisation_that_failed_this_time(integration, client, state, send):
    client.get_assets.side_effect = lambda org_id: [asset(org_id)]
    await pull(integration, organisation_ids=[10, 11])

    async def one_fails(org_id):
        if org_id == 11:
            raise TelematicsGuruServerError("down", status_code=500)
        return [asset(10, connected="2026-12-16T17:30:00")]

    client.get_assets.side_effect = one_fails
    await pull(integration, organisation_ids=[10, 11])
    assert set(state["no-source"]["last_seen"]) == {"10", "11"}


@pytest.mark.asyncio
async def test_pull_reads_every_organisation_the_account_sees_when_none_is_set(integration, client, state, send):
    client.get_organisations.return_value = [{"id": 10}, {"id": 11}, {"id": 10}, {"id": "x"}]
    client.get_assets.side_effect = lambda org_id: [asset(org_id * 100)]
    result = await pull(integration)
    assert sorted(c.args[0] for c in client.get_assets.await_args_list) == [10, 11]
    assert result["observations_sent"] == 2


@pytest.mark.asyncio
async def test_pull_fails_with_a_clear_reason_when_the_account_sees_no_organisation(integration, client, state):
    client.get_organisations.return_value = []
    with pytest.raises(IntegrationConfigurationError, match="can't see any organisation"):
        await pull(integration)


@pytest.mark.asyncio
async def test_pull_sends_the_other_organisations_when_one_fails_and_warns_once_a_day(
    integration, client, state, send, activity
):
    def get_assets(org_id):
        if org_id == 11:
            raise TelematicsGuruAPIError("refused", status_code=403)
        return [asset(1)]

    client.get_assets.side_effect = get_assets
    result = await pull(integration, organisation_ids=[10, 11])
    assert result["observations_sent"] == 1
    assert result["organisations_failed"] == [11]
    title = activity.await_args.kwargs["title"]
    assert title == "Telematics Guru didn't send vehicles for organisation 11 because the account can't see that organisation"

    activity.reset_mock()
    await pull(integration, organisation_ids=[10, 11])
    activity.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_fails_when_no_organisation_answers(integration, client, state, send):
    client.get_assets.side_effect = TelematicsGuruServerError("down", status_code=503)
    with pytest.raises(IntegrationConnectionError) as excinfo:
        await pull(integration, organisation_ids=[10])
    assert excinfo.value.status_code == 503
    send.assert_not_awaited()
    assert "run-lock" not in state


@pytest.mark.asyncio
async def test_pull_names_the_organisation_the_account_cant_see(integration, client, state, send):
    client.get_assets.side_effect = TelematicsGuruAPIError("No access.", status_code=403)
    with pytest.raises(IntegrationConfigurationError, match="organisation 10 because the account can't see"):
        await pull(integration, organisation_ids=[10])
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_waits_for_every_organisation_before_raising_an_unexpected_error(integration, client, state, send):
    finished = []

    async def get_assets(org_id):
        if org_id == 10:
            raise RuntimeError("bug")
        await asyncio.sleep(0.01)
        finished.append(org_id)
        return [asset(org_id)]

    client.get_assets.side_effect = get_assets
    with pytest.raises(RuntimeError):
        await pull(integration, organisation_ids=[10, 11])
    assert finished == [11]


@pytest.mark.asyncio
async def test_pull_keeps_what_came_through_when_the_token_is_refused_for_one_organisation(
    integration, client, state, send
):
    async def get_assets(org_id):
        if org_id == 11:
            raise TelematicsGuruAuthError("token refused")
        return [asset(1)]

    client.get_assets.side_effect = get_assets
    result = await pull(integration, organisation_ids=[10, 11])
    assert result["observations_sent"] == 1
    assert result["organisations_failed"] == [11]


@pytest.mark.asyncio
async def test_pull_keeps_the_category_and_code_when_every_organisation_is_hidden(integration, client, state, send):
    client.get_assets.side_effect = TelematicsGuruAPIError("refused", status_code=403)
    with pytest.raises(IntegrationConfigurationError, match="any of the 2 organisations") as excinfo:
        await pull(integration, organisation_ids=[10, 11])
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_pull_reports_the_failure_that_may_pass_when_organisations_fail_differently(
    integration, client, state, send
):
    async def get_assets(org_id):
        if org_id == 10:
            raise TelematicsGuruAPIError("refused", status_code=403)
        raise TelematicsGuruConnectionError("Telematics Guru couldn't be reached.")

    client.get_assets.side_effect = get_assets
    with pytest.raises(IntegrationConnectionError, match="Organisation 11"):
        await pull(integration, organisation_ids=[10, 11])


@pytest.mark.asyncio
async def test_a_failed_pull_is_left_to_the_runner_to_log_once(integration, client, state, send, activity):
    client.get_assets.side_effect = TelematicsGuruAPIError("refused", status_code=403)
    with pytest.raises(IntegrationConfigurationError):
        await pull(integration, organisation_ids=[10])
    activity.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_retries_a_brief_outage(integration, client, state, send):
    client.get_assets.side_effect = [TelematicsGuruServerError("down", status_code=502), [asset(1)]]
    result = await pull(integration, organisation_ids=[10])
    assert result["observations_sent"] == 1


@pytest.mark.asyncio
async def test_pull_fails_as_an_auth_error_when_the_password_changed(integration, client, state, send):
    client.authenticate.side_effect = TelematicsGuruAuthError("Invalid login credentials.")
    with pytest.raises(IntegrationAuthError, match="Invalid login credentials"):
        await pull(integration, organisation_ids=[10])
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_fails_as_an_auth_error_when_the_token_is_refused_midway(integration, client, state, send):
    client.get_assets.side_effect = TelematicsGuruAuthError("token refused")
    with pytest.raises(IntegrationAuthError):
        await pull(integration, organisation_ids=[10, 11])


@pytest.mark.asyncio
async def test_pull_refuses_an_address_that_is_not_telematics_guru(integration, client, state):
    integration.configurations[0].data = {**AUTH_DATA, "base_url": "https://evil.example.com"}
    client.cls.side_effect = handlers.TelematicsGuruInvalidAddressError("not telematics guru")
    with pytest.raises(IntegrationConfigurationError):
        await pull(integration, organisation_ids=[10])


@pytest.mark.asyncio
async def test_pull_without_sign_in_settings(integration, client, state):
    integration.configurations = []
    with pytest.raises(ConfigurationNotFound):
        await pull(integration)


@pytest.mark.asyncio
async def test_pull_skips_while_the_previous_run_is_going(integration, client, state, send):
    state["run-lock"] = {"ttl": 600}
    result = await pull(integration, organisation_ids=[10])
    assert result == {"skipped": "The previous run was still going."}
    client.get_assets.assert_not_awaited()
    assert "run-lock" in state  # still the other run's


@pytest.mark.asyncio
async def test_pull_sends_in_batches_and_saves_after_each(integration, client, state, send, mocker):
    mocker.patch.object(handlers, "OBSERVATION_BATCH_SIZE", 2)
    client.get_assets.return_value = [asset(i) for i in range(5)]
    send.side_effect = [None, RuntimeError("gundi down")]
    with pytest.raises(RuntimeError):
        await pull(integration, organisation_ids=[10])
    assert send.await_count == 2
    assert len(state["no-source"]["last_seen"]) == 2
    assert "run-lock" not in state


@pytest.mark.asyncio
async def test_pull_ignores_damaged_saved_state(integration, client, state, send):
    state["no-source"] = {"last_seen": {"1": 12345, "2": None}}
    client.get_assets.return_value = [asset(1)]
    assert (await pull(integration, organisation_ids=[10]))["observations_sent"] == 1
