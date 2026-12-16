"""Async client for the Telematics Guru Client API.

This module has no Gundi or template imports on purpose: it takes plain
values, returns the API's JSON, and raises its own exceptions. Retries and
backoff belong to the caller (see app/actions/handlers.py).
"""
import logging
import time
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api-emea04.telematics.guru"
DEFAULT_TIMEOUT_SECONDS = 30.0
# Refresh the token this many seconds before it expires
TOKEN_EXPIRY_BUFFER_SECONDS = 60
# Used when the authenticate response carries no expires_in
DEFAULT_TOKEN_LIFETIME_SECONDS = 3600


class TelematicsGuruError(Exception):
    """Base class for every error this client raises."""


class TelematicsGuruAuthError(TelematicsGuruError):
    """The API rejected the credentials or the token (HTTP 401/403)."""


class TelematicsGuruRateLimitError(TelematicsGuruError):
    """The API throttled the request (HTTP 429). Safe to retry later."""


class TelematicsGuruServerError(TelematicsGuruError):
    """The API failed on its side (HTTP 5xx). Safe to retry later."""


class TelematicsGuruConnectionError(TelematicsGuruError):
    """The API could not be reached or did not answer in time. Safe to retry."""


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


def _error_description(response: httpx.Response) -> Optional[str]:
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("error_description") if isinstance(body, dict) else None
    return detail if isinstance(detail, str) and detail.strip() else None


class TelematicsGuruClient:
    """Authenticates with username/password (and optional OTP), keeps the
    bearer token for the life of the instance, and wraps the endpoints the
    connector uses.

    Use it as an async context manager so the HTTP connection is closed:

        async with TelematicsGuruClient(base_url, username, password) as client:
            assets = await client.get_assets(organisation_id)
    """

    def __init__(
        self,
        base_url: Optional[str],
        username: str,
        password: str,
        otp: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self._username = username
        self._password = password
        self._otp = otp
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._token: Optional[str] = None
        self._token_expires_at: float = 0

    async def __aenter__(self) -> "TelematicsGuruClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Send one request and map failures to this module's exceptions."""
        url = f"{self._base_url}{path}"
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.TransportError as e:
            raise TelematicsGuruConnectionError(
                f"{method} {path} failed: {type(e).__name__}"
            ) from e
        status = response.status_code
        if status < 400:
            return response
        message = f"{method} {path} returned HTTP {status}"
        if status in (401, 403):
            raise TelematicsGuruAuthError(message)
        if status == 429:
            raise TelematicsGuruRateLimitError(message)
        if status >= 500:
            raise TelematicsGuruServerError(message)
        raise TelematicsGuruAPIError(message, status_code=status, detail=_error_description(response))

    async def authenticate(self) -> str:
        """POST /v1/user/authenticate. Returns the bearer token, reusing the
        current one while it is still valid."""
        now = time.time()
        if self._token and self._token_expires_at > now + TOKEN_EXPIRY_BUFFER_SECONDS:
            return self._token

        form = {"Username": self._username, "Password": self._password}
        if self._otp:
            form["Otp"] = self._otp
        try:
            response = await self._send("POST", "/v1/user/authenticate", data=form)
        except TelematicsGuruAPIError as e:
            # Wrong credentials come back as HTTP 400 "invalid_credentials"
            if e.status_code == 400:
                raise TelematicsGuruAuthError(
                    e.detail or "Telematics Guru didn't accept the username and password."
                ) from e
            raise
        data = response.json()
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise TelematicsGuruAuthError(
                "The authenticate response did not contain an access_token"
            )
        self._token = token
        self._token_expires_at = now + (data.get("expires_in") or DEFAULT_TOKEN_LIFETIME_SECONDS)
        return token

    async def test_connection(self) -> None:
        """Raises TelematicsGuruAuthError when the credentials are rejected."""
        await self.authenticate()

    async def _request(self, method: str, path: str, json: Optional[dict] = None) -> Any:
        token = await self.authenticate()
        response = await self._send(
            method,
            path,
            json=json,
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        )
        return response.json() if response.content else None

    @staticmethod
    def _as_list(data: Any) -> List[Dict[str, Any]]:
        return data if isinstance(data, list) else []

    async def get_assets(self, organisation_id: int) -> List[Dict[str, Any]]:
        """GET /v1/organisation/{organisationId}/asset"""
        return self._as_list(
            await self._request("GET", f"/v1/organisation/{organisation_id}/asset")
        )

    async def get_tagged_asset_locations(self, organisation_id: int) -> List[Dict[str, Any]]:
        """GET /v1/organisation/{organisationId}/taggedAssetLocations"""
        return self._as_list(
            await self._request("GET", f"/v1/organisation/{organisation_id}/taggedAssetLocations")
        )

    async def get_asset_readings(self, asset_id: int) -> List[Dict[str, Any]]:
        """GET /v1/asset/{assetId}/readings"""
        return self._as_list(await self._request("GET", f"/v1/asset/{asset_id}/readings"))

    async def capture_reading(self, asset_id: int, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """POST /v1/asset/{assetId}/capturereading"""
        return self._as_list(
            await self._request("POST", f"/v1/asset/{asset_id}/capturereading", json=payload)
        )
