from typing import Optional

import pydantic

from app.actions.core import (
    AuthActionConfiguration,
    ExecutableActionMixin,
    PullActionConfiguration,
    PushActionConfiguration,
)
from app.services.errors import ConfigurationNotFound
from app.services.utils import (
    FieldWithUIOptions,
    GlobalUISchemaOptions,
    UIOptions,
    find_config_for_action,
)


class TelematicsGuruAuthConfig(AuthActionConfiguration, ExecutableActionMixin):
    username: str = FieldWithUIOptions(
        ...,
        title="Username",
        description="Username of the Telematics Guru account.",
    )
    password: pydantic.SecretStr = FieldWithUIOptions(
        ...,
        format="password",
        title="Password",
        description="Password of the Telematics Guru account.",
        ui_options=UIOptions(widget="password"),
    )
    base_url: Optional[str] = FieldWithUIOptions(
        None,
        title="API base URL",
        description=(
            "Telematics Guru API server for your region, e.g. "
            "https://api-emea04.telematics.guru. Leave empty to use the default."
        ),
    )
    # TODO: a one-time password expires in seconds, so a stored value only
    # works for a manual "test credentials" run. Decide whether accounts with
    # two-factor authentication are supported, and remove this field if not.
    otp: Optional[pydantic.SecretStr] = FieldWithUIOptions(
        None,
        format="password",
        title="One-time password",
        description="Only for accounts with two-factor authentication.",
        ui_options=UIOptions(widget="password"),
    )

    ui_global_options = GlobalUISchemaOptions(
        order=["username", "password", "base_url", "otp"],
    )


def get_auth_config(integration) -> TelematicsGuruAuthConfig:
    auth_config = find_config_for_action(
        configurations=integration.configurations,
        action_id="auth",
    )
    if not auth_config:
        raise ConfigurationNotFound(
            f"Authentication settings for integration {str(integration.id)} "
            "are missing. Please fix the integration setup in the portal."
        )
    return TelematicsGuruAuthConfig.parse_obj(auth_config.data)


class _OrganisationPullConfig(PullActionConfiguration):
    organisation_id: int = FieldWithUIOptions(
        ...,
        title="Organisation ID",
        description="ID of the Telematics Guru organisation to read from.",
    )
    subject_type: str = FieldWithUIOptions(
        "vehicle",
        title="Subject type",
        description="EarthRanger subject type given to the tracked assets.",
    )

    ui_global_options = GlobalUISchemaOptions(
        order=["organisation_id", "subject_type"],
    )

    @pydantic.validator("subject_type")
    def normalize_subject_type(cls, value):
        value = (value or "").strip().lower()
        if not value:
            raise ValueError("Subject type cannot be empty")
        return value


class PullAssetsConfig(_OrganisationPullConfig):
    """Latest position of every asset in the organisation."""


class PullTaggedLocationsConfig(_OrganisationPullConfig):
    """Latest position of every tagged (Bluetooth) asset in the organisation."""


class PushReadingActionConfig(PushActionConfiguration):
    """No settings: the asset and the reading arrive in the pushed data."""


class AssetReadingPayload(pydantic.BaseModel):
    """An odometer or run-hour reading (Telematics Guru AssetReading)."""

    assetId: int
    timeUtc: str
    odometerReadingMeters: Optional[int] = None
    runHourReadingSeconds: Optional[int] = None
    createdUserId: Optional[int] = None
