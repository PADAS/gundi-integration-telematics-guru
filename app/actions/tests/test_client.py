import httpx
import pytest

from app.services.client import (
    TelematicsGuruAPIError,
    TelematicsGuruAuthError,
    TelematicsGuruClient,
    TelematicsGuruConnectionError,
    TelematicsGuruRateLimitError,
    TelematicsGuruServerError,
)

BASE_URL = "https://api.example.telematics.guru"
TOKEN_RESPONSE = {"access_token": "token-abc", "token_type": "bearer", "expires_in": 3600}


def make_client(handler, **kwargs):
    requests = []

    def recording_handler(request):
        requests.append(request)
        return handler(request)

    client = TelematicsGuruClient(
        base_url=BASE_URL + "/", username="ranger", password="s3cret",
        transport=httpx.MockTransport(recording_handler), **kwargs,
    )
    return client, requests


def api(data_response):
    """A handler that authenticates and answers every other call with data_response."""
    def handler(request):
        if request.url.path == "/v1/user/authenticate":
            return httpx.Response(200, json=TOKEN_RESPONSE)
        return data_response
    return handler


@pytest.mark.asyncio
async def test_authenticate_posts_credentials_as_form():
    client, requests = make_client(api(httpx.Response(200, json=[])), otp="123456")
    async with client:
        assert await client.authenticate() == "token-abc"
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/v1/user/authenticate"
    assert request.content == b"Username=ranger&Password=s3cret&Otp=123456"


@pytest.mark.asyncio
async def test_authenticate_omits_otp_when_not_set():
    client, requests = make_client(api(httpx.Response(200, json=[])))
    async with client:
        await client.authenticate()
    assert b"Otp" not in requests[0].content


@pytest.mark.asyncio
async def test_token_is_reused_across_requests():
    client, requests = make_client(api(httpx.Response(200, json=[{"id": 1}])))
    async with client:
        assert await client.get_assets(7) == [{"id": 1}]
        await client.get_tagged_asset_locations(7)
    paths = [r.url.path for r in requests]
    assert paths == [
        "/v1/user/authenticate",
        "/v1/organisation/7/asset",
        "/v1/organisation/7/taggedAssetLocations",
    ]
    assert requests[1].headers["Authorization"] == "Bearer token-abc"


@pytest.mark.asyncio
async def test_capture_reading_posts_json():
    client, requests = make_client(api(httpx.Response(200, json=[{"assetId": 9}])))
    payload = {"assetId": 9, "timeUtc": "2026-02-20T10:00:00Z", "odometerReadingMeters": 1500}
    async with client:
        assert await client.capture_reading(9, payload) == [{"assetId": 9}]
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/v1/asset/9/capturereading"
    assert httpx.Response(200, content=requests[1].content).json() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {"unexpected": "object"}])
async def test_non_list_responses_become_empty_lists(body):
    response = httpx.Response(200, json=body) if body is not None else httpx.Response(204)
    client, _ = make_client(api(response))
    async with client:
        assert await client.get_assets(7) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_credentials_raise_auth_error(status):
    client, _ = make_client(lambda request: httpx.Response(status, json={"message": "nope"}))
    async with client:
        with pytest.raises(TelematicsGuruAuthError):
            await client.test_connection()


@pytest.mark.asyncio
async def test_wrong_password_answered_with_400_raises_auth_error():
    body = {"error": "invalid_credentials", "error_description": "Invalid login credentials."}
    client, _ = make_client(lambda request: httpx.Response(400, json=body))
    async with client:
        with pytest.raises(TelematicsGuruAuthError, match="Invalid login credentials."):
            await client.test_connection()


@pytest.mark.asyncio
async def test_400_on_sign_in_without_description_still_raises_auth_error():
    client, _ = make_client(lambda request: httpx.Response(400, text="Bad Request"))
    async with client:
        with pytest.raises(TelematicsGuruAuthError, match="didn't accept"):
            await client.test_connection()


@pytest.mark.asyncio
async def test_400_on_data_calls_stays_an_api_error():
    client, _ = make_client(api(httpx.Response(400)))
    async with client:
        with pytest.raises(TelematicsGuruAPIError):
            await client.get_assets(7)


@pytest.mark.asyncio
async def test_authenticate_without_token_raises_auth_error():
    client, _ = make_client(lambda request: httpx.Response(200, json={}))
    async with client:
        with pytest.raises(TelematicsGuruAuthError):
            await client.authenticate()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [
    (401, TelematicsGuruAuthError),
    (429, TelematicsGuruRateLimitError),
    (500, TelematicsGuruServerError),
    (503, TelematicsGuruServerError),
])
async def test_data_errors_map_to_client_exceptions(status, error):
    client, _ = make_client(api(httpx.Response(status)))
    async with client:
        with pytest.raises(error):
            await client.get_assets(7)


@pytest.mark.asyncio
async def test_other_4xx_raise_api_error_with_status():
    client, _ = make_client(api(httpx.Response(404)))
    async with client:
        with pytest.raises(TelematicsGuruAPIError) as excinfo:
            await client.get_assets(7)
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_transport_failures_raise_connection_error():
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    client, _ = make_client(handler)
    async with client:
        with pytest.raises(TelematicsGuruConnectionError):
            await client.get_assets(7)


@pytest.mark.asyncio
async def test_errors_do_not_leak_the_password():
    client, _ = make_client(lambda request: httpx.Response(401))
    async with client:
        with pytest.raises(TelematicsGuruAuthError) as excinfo:
            await client.authenticate()
    assert "s3cret" not in str(excinfo.value)
