import httpx
import pytest

from app.actions.client import (
    DEFAULT_BASE_URL,
    TelematicsGuruAPIError,
    TelematicsGuruAuthError,
    TelematicsGuruBadResponseError,
    TelematicsGuruClient,
    TelematicsGuruConnectionError,
    TelematicsGuruInvalidAddressError,
    TelematicsGuruRateLimitError,
    TelematicsGuruServerError,
    normalize_base_url,
)

BASE_URL = "https://api-emea04.telematics.guru"
TOKEN_RESPONSE = {"access_token": "token-abc", "token_type": "bearer", "expires_in": 3600}


def make_client(handler, base_url=BASE_URL + "/"):
    requests = []

    def recording_handler(request):
        requests.append(request)
        return handler(request)

    client = TelematicsGuruClient(
        base_url=base_url, username="ranger", password="s3cret",
        transport=httpx.MockTransport(recording_handler),
    )
    return client, requests


def api(data_response):
    """A handler that signs in and answers every other call with data_response."""
    def handler(request):
        if request.url.path == "/v1/user/authenticate":
            return httpx.Response(200, json=TOKEN_RESPONSE)
        return data_response
    return handler


# API address

@pytest.mark.parametrize("value,expected", [
    (None, DEFAULT_BASE_URL),
    ("", DEFAULT_BASE_URL),
    ("https://api-emea03.telematics.guru", "https://api-emea03.telematics.guru"),
    ("https://api-emea03.telematics.guru/v2/organisation/4317/assetlocations", "https://api-emea03.telematics.guru"),
    ("api-emea04.telematics.guru", "https://api-emea04.telematics.guru"),
    ("  HTTPS://API-EMEA04.Telematics.Guru/  ", "https://api-emea04.telematics.guru"),
])
def test_normalize_base_url_keeps_scheme_and_host(value, expected):
    assert normalize_base_url(value) == expected


@pytest.mark.parametrize("value", [
    "http://api-emea04.telematics.guru",
    "https://evil.example.com",
    "https://telematics.guru.evil.example.com",
    "https://user:pw@api-emea04.telematics.guru",
    "https://api-emea04.telematics.guru:notaport",
])
def test_normalize_base_url_refuses_other_servers(value):
    with pytest.raises(TelematicsGuruInvalidAddressError):
        normalize_base_url(value)


def test_client_refuses_other_servers_before_sending_anything():
    with pytest.raises(TelematicsGuruInvalidAddressError):
        make_client(api(httpx.Response(200, json=[])), base_url="https://evil.example.com")


# Sign-in

@pytest.mark.asyncio
async def test_authenticate_posts_credentials_as_form():
    client, requests = make_client(api(httpx.Response(200, json=[])))
    async with client:
        assert await client.authenticate() == "token-abc"
    [request] = requests
    assert str(request.url) == f"{BASE_URL}/v1/user/authenticate"
    assert request.method == "POST"
    assert b"Username=ranger" in request.content and b"Password=s3cret" in request.content


@pytest.mark.asyncio
async def test_token_is_reused_while_valid():
    client, requests = make_client(api(httpx.Response(200, json=[])))
    async with client:
        await client.get_assets(7)
        await client.get_assets(8)
    assert [r.url.path for r in requests] == [
        "/v1/user/authenticate", "/v1/organisation/7/asset", "/v1/organisation/8/asset",
    ]
    assert requests[1].headers["Authorization"] == "Bearer token-abc"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403])
async def test_rejected_sign_in_raises_auth_error_in_the_connectors_own_words(status):
    body = {"error": "invalid_credentials", "error_description": "Wrong password s3cret for ranger."}
    client, _ = make_client(lambda request: httpx.Response(status, json=body))
    async with client:
        with pytest.raises(TelematicsGuruAuthError) as excinfo:
            await client.test_connection()
    assert str(excinfo.value) == "Telematics Guru didn't accept the username and password."


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["has space", "line\nbreak", "naïve"])
async def test_a_token_that_cant_go_in_a_header_is_a_bad_response(token):
    client, _ = make_client(lambda request: httpx.Response(200, json={"access_token": token, "expires_in": 3600}))
    async with client:
        with pytest.raises(TelematicsGuruBadResponseError) as excinfo:
            await client.test_connection()
    assert token not in str(excinfo.value)


@pytest.mark.asyncio
async def test_a_short_lived_token_is_still_reused():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/user/authenticate":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 30})
        return httpx.Response(200, json=[])

    client, _ = make_client(handler)
    async with client:
        await client.get_organisations()
        await client.get_organisations()
    assert calls.count("/v1/user/authenticate") == 1


@pytest.mark.asyncio
async def test_rejected_sign_in_without_reason_still_raises_auth_error():
    client, _ = make_client(lambda request: httpx.Response(400, text="Bad Request"))
    async with client:
        with pytest.raises(TelematicsGuruAuthError, match="didn't accept"):
            await client.test_connection()


@pytest.mark.asyncio
async def test_auth_error_never_quotes_the_credentials():
    client, _ = make_client(lambda request: httpx.Response(400, text="nope"))
    async with client:
        with pytest.raises(TelematicsGuruAuthError) as excinfo:
            await client.test_connection()
    assert "ranger" not in str(excinfo.value) and "s3cret" not in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(200, json={}),
    httpx.Response(200, json={"access_token": ""}),
    httpx.Response(200, text="<html>maintenance</html>"),
])
async def test_sign_in_answer_without_token_is_a_bad_response(response):
    client, _ = make_client(lambda request: response)
    async with client:
        with pytest.raises(TelematicsGuruBadResponseError):
            await client.authenticate()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [
    (429, TelematicsGuruRateLimitError),
    (500, TelematicsGuruServerError),
    (503, TelematicsGuruServerError),
])
async def test_sign_in_outage_is_not_an_auth_error(status, error):
    client, _ = make_client(lambda request: httpx.Response(status))
    async with client:
        with pytest.raises(error):
            await client.test_connection()


# Data calls

@pytest.mark.asyncio
async def test_get_assets_returns_the_dicts_in_the_list():
    client, _ = make_client(api(httpx.Response(200, json=[{"id": 1}, "junk", {"id": 2}])))
    async with client:
        assert await client.get_assets(7) == [{"id": 1}, {"id": 2}]


@pytest.mark.asyncio
async def test_get_organisations():
    client, requests = make_client(api(httpx.Response(200, json=[{"id": 4317, "name": "Org"}])))
    async with client:
        assert await client.get_organisations() == [{"id": 4317, "name": "Org"}]
    assert requests[-1].url.path == "/v1/user/organisation"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"items": []}),
    httpx.Response(200, text="<html>maintenance</html>"),
])
async def test_data_that_is_not_a_list_is_a_bad_response(response):
    client, _ = make_client(api(response))
    async with client:
        with pytest.raises(TelematicsGuruBadResponseError):
            await client.get_assets(7)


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
async def test_no_access_to_an_organisation_is_not_an_auth_error():
    client, _ = make_client(api(httpx.Response(403, json="No access.")))
    async with client:
        with pytest.raises(TelematicsGuruAPIError) as excinfo:
            await client.get_assets(7)
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_transport_failures_raise_connection_error():
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client, _ = make_client(handler)
    async with client:
        with pytest.raises(TelematicsGuruConnectionError):
            await client.get_assets(7)


@pytest.mark.asyncio
async def test_timeouts_raise_connection_error():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    client, _ = make_client(handler)
    async with client:
        with pytest.raises(TelematicsGuruConnectionError, match="in time"):
            await client.get_assets(7)
