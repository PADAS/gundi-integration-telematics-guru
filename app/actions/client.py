"""Async client for the Telematics Guru API.

This module has no Gundi or template imports on purpose: it takes plain
values, returns the API's JSON, and raises its own exceptions. Retries and
backoff belong to the caller (see app/actions/handlers.py).
"""
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

DEFAULT_BASE_URL = "https://api-emea04.telematics.guru"
DEFAULT_TIMEOUT_SECONDS = 30.0
# Refresh the token this many seconds before it expires
TOKEN_EXPIRY_BUFFER_SECONDS = 60
# Used when the sign-in answer carries no expires_in
DEFAULT_TOKEN_LIFETIME_SECONDS = 3600
# The only hosts credentials are ever sent to
ALLOWED_HOST_SUFFIX = ".telematics.guru"


class TelematicsGuruError(Exception):
    """Base class for every error this client raises."""


class TelematicsGuruInvalidAddressError(TelematicsGuruError):
    """The API address is not a Telematics Guru server, so no credentials are sent to it."""


class TelematicsGuruAuthError(TelematicsGuruError):
    """Telematics Guru did not accept the username and password, or the token (HTTP 401)."""


class TelematicsGuruRateLimitError(TelematicsGuruError):
    """The API throttled the request (HTTP 429). Safe to retry later."""


class TelematicsGuruServerError(TelematicsGuruError):
    """The API failed on its side (HTTP 5xx). Safe to retry later."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class TelematicsGuruConnectionError(TelematicsGuruError):
    """The API could not be reached or did not answer in time. Safe to retry."""


class TelematicsGuruBadResponseError(TelematicsGuruError):
    """The API answered with something that is not the JSON it documents."""


class TelematicsGuruAPIError(TelematicsGuruError):
    """Any other unsuccessful response (HTTP 4xx). A retry will not help."""

    def __init__(self, message: str, status_code: int, detail: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        # The API's own explanation (error_description), when it sends one
        self.detail = detail


# What a caller may retry: the failure is on the provider's side or in transit.
TRANSIENT_ERRORS = (
    TelematicsGuruRateLimitError,
    TelematicsGuruServerError,
    TelematicsGuruConnectionError,
)


def normalize_base_url(value: Optional[str]) -> str:
    """The API's scheme and host, from an address that may carry a path
    (people often paste a full endpoint URL). Raises
    TelematicsGuruInvalidAddressError unless it is https on *.telematics.guru."""
    text = (value or "").strip() or DEFAULT_BASE_URL
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as e:
        raise TelematicsGuruInvalidAddressError("The API address isn't a valid URL.") from e
    if parts.scheme != "https" or not host.endswith(ALLOWED_HOST_SUFFIX) or parts.username or parts.password:
        raise TelematicsGuruInvalidAddressError(
            "The API address must be a Telematics Guru server starting with https:// "
            "and ending in .telematics.guru, for example https://api-emea04.telematics.guru."
        )
    return f"https://{host}" + (f":{port}" if port else "")


# Printable ASCII without spaces: what fits in an Authorization header
_TOKEN = re.compile(r"[\x21-\x7e]+")


def _error_description(response: httpx.Response) -> Optional[str]:
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("error_description") if isinstance(body, dict) else None
    return detail.strip() if isinstance(detail, str) and detail.strip() else None


def _json(response: httpx.Response, what: str) -> Any:
    try:
        return response.json()
    except ValueError as e:
        raise TelematicsGuruBadResponseError(f"Telematics Guru sent {what} that isn't JSON.") from e


def _list(data: Any, what: str) -> List[Dict[str, Any]]:
    if not isinstance(data, list):
        raise TelematicsGuruBadResponseError(f"Telematics Guru sent {what} that isn't a list.")
    return [item for item in data if isinstance(item, dict)]


class TelematicsGuruClient:
    """Signs in with a username and password, keeps the bearer token for the
    life of the instance, and wraps the endpoints the connector uses.

    Use it as an async context manager so the HTTP connection is closed:

        async with TelematicsGuruClient(base_url, username, password) as client:
            assets = await client.get_assets(organisation_id)
    """

    def __init__(
        self,
        base_url: Optional[str],
        username: str,
        password: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._base_url = normalize_base_url(base_url)
        self._username = username
        self._password = password
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._token: Optional[str] = None
        self._token_expires_at: float = 0

    @property
    def base_url(self) -> str:
        return self._base_url

    async def __aenter__(self) -> "TelematicsGuruClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Send one request and map failures to this module's exceptions.

        Messages are plain words shown in the portal: no path, header, form
        body or HTTP code (the template adds the code from status_code). The
        httpx error stays chained as the cause, for the runner's own logs."""
        url = f"{self._base_url}{path}"
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise TelematicsGuruConnectionError("Telematics Guru didn't answer in time.") from e
        except httpx.TransportError as e:
            raise TelematicsGuruConnectionError("Telematics Guru couldn't be reached.") from e
        status = response.status_code
        if status < 400:
            return response
        if status == 401:
            # A 403 is not this: it means the account can't see an organisation
            raise TelematicsGuruAuthError("Telematics Guru didn't accept the sign-in token.")
        if status == 429:
            raise TelematicsGuruRateLimitError("Telematics Guru asked Gundi to slow down.")
        if status >= 500:
            raise TelematicsGuruServerError("Telematics Guru had a problem on its side.", status_code=status)
        # The provider's own text stays out of the message (it could quote what
        # was sent); it is kept on the exception as `detail` for the code
        raise TelematicsGuruAPIError(
            "Telematics Guru refused the request.", status_code=status, detail=_error_description(response),
        )

    async def authenticate(self) -> str:
        """POST /v1/user/authenticate. Returns the bearer token, reusing the
        current one while it is still valid."""
        now = time.time()
        if self._token and self._token_expires_at > now:
            return self._token

        form = {"Username": self._username, "Password": self._password}
        try:
            response = await self._send("POST", "/v1/user/authenticate", data=form)
        except (TelematicsGuruAuthError, TelematicsGuruAPIError) as e:
            # Wrong credentials come back as HTTP 400 "invalid_credentials"
            if isinstance(e, TelematicsGuruAuthError) or e.status_code in (400, 403):
                raise TelematicsGuruAuthError("Telematics Guru didn't accept the username and password.") from e
            raise
        data = _json(response, "a sign-in answer")
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise TelematicsGuruBadResponseError("Telematics Guru answered the sign-in without a token.")
        if not _TOKEN.fullmatch(token):
            # It couldn't go in a header, and the header error could quote it
            raise TelematicsGuruBadResponseError("Telematics Guru answered the sign-in with a token it can't use.")
        lifetime = data.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
            lifetime = DEFAULT_TOKEN_LIFETIME_SECONDS
        self._token = token
        # Renew a little early; a short-lived token keeps half its life, so it is still reused
        self._token_expires_at = now + lifetime - min(TOKEN_EXPIRY_BUFFER_SECONDS, lifetime / 2)
        return token

    async def test_connection(self) -> None:
        """Raises TelematicsGuruAuthError when the credentials are rejected."""
        await self.authenticate()

    async def _get(self, path: str, what: str) -> Any:
        token = await self.authenticate()
        response = await self._send(
            "GET", path, headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        )
        return _json(response, what)

    async def get_organisations(self) -> List[Dict[str, Any]]:
        """GET /v1/user/organisation: the organisations the account can see."""
        return _list(await self._get("/v1/user/organisation", "the organisation list"), "the organisation list")

    async def get_assets(self, organisation_id: int) -> List[Dict[str, Any]]:
        """GET /v1/organisation/{organisationId}/asset: every asset with its latest position."""
        return _list(
            await self._get(f"/v1/organisation/{organisation_id}/asset", "the asset list"), "the asset list",
        )
