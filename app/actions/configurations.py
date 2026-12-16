from typing import List, Optional

import pydantic

from app import settings
from app.actions.core import (
    AuthActionConfiguration,
    ExecutableActionMixin,
    PullActionConfiguration,
)
from app.services.errors import ConfigurationNotFound
from app.services.utils import (
    FieldWithUIOptions,
    GlobalUISchemaOptions,
    UIOptions,
    find_config_for_action,
)

# The client checks this address like any other before using it
DEFAULT_BASE_URL = (settings.TELEMATICS_GURU_API_BASE_URL or "").strip() or "https://api-emea04.telematics.guru"

# Without a subject type EarthRanger makes new subjects rangers; Telematics Guru tracks vehicles
# (as Wells Fargo Tracking, CarTrack, iTrackLive and Gestfrota, which default to truck).
DEFAULT_SUBJECT_TYPE = "truck"
SUBJECT_TYPE_MAX_LENGTH = 40  # EarthRanger's SubjectSubType.value


class TelematicsGuruAuthConfig(AuthActionConfiguration, ExecutableActionMixin):
    username: str = FieldWithUIOptions(
        ...,
        title="Username",
        description="The username (usually an email address) of the Telematics Guru account that sees the vehicles.",
    )
    password: pydantic.SecretStr = FieldWithUIOptions(
        ...,
        format="password",
        title="Password",
        description="The password of the Telematics Guru account.",
        ui_options=UIOptions(widget="password"),
    )
    base_url: Optional[str] = FieldWithUIOptions(
        DEFAULT_BASE_URL,
        title="API address",
        description=(
            "The Telematics Guru server the account is on, for example https://api-emea04.telematics.guru. "
            f"Leave it as {DEFAULT_BASE_URL} unless the tracking company gave you another one."
        ),
    )

    ui_global_options = GlobalUISchemaOptions(
        order=["username", "password", "base_url"],
    )

    @pydantic.validator("username")
    def username_is_not_blank(cls, value: str) -> str:
        # A username pasted with a space at either end would be refused as wrong credentials
        if not value or not value.strip():
            raise ValueError("the username must not be blank")
        return value.strip()

    @pydantic.validator("password")
    def password_is_not_blank(cls, value: pydantic.SecretStr) -> pydantic.SecretStr:
        if not value.get_secret_value():
            raise ValueError("the password must not be blank")
        return value

    @pydantic.validator("base_url", pre=True, always=True)
    def blank_base_url_is_the_default(cls, value):
        # The portal saves a cleared field as "". Whether the address can be
        # used is checked when it is, so the sign-in check can say what's wrong.
        if value is None or (isinstance(value, str) and not value.strip()):
            return DEFAULT_BASE_URL
        return value.strip() if isinstance(value, str) else value


def get_auth_config(integration) -> TelematicsGuruAuthConfig:
    auth_config = find_config_for_action(
        configurations=integration.configurations,
        action_id="auth",
    )
    if not auth_config:
        raise ConfigurationNotFound(
            f"The sign-in settings of connection {integration.id} are missing. "
            "Add the Telematics Guru username and password in the portal."
        )
    return TelematicsGuruAuthConfig.parse_obj(auth_config.data)


class PullAssetsConfig(PullActionConfiguration):
    organisation_ids: Optional[List[int]] = FieldWithUIOptions(
        None,
        title="Organisation IDs",
        description=(
            "The Telematics Guru organisations to get vehicles from. Leave it empty to get vehicles from every "
            "organisation the account can see. The sign-in check lists them with their IDs."
        ),
    )
    subject_type: Optional[str] = FieldWithUIOptions(
        DEFAULT_SUBJECT_TYPE,
        title="Subject subtype",
        max_length=SUBJECT_TYPE_MAX_LENGTH,
        description=(
            "The EarthRanger subject subtype given to vehicles seen for the first time, for example car. "
            f"Leave it empty to use {DEFAULT_SUBJECT_TYPE}. Vehicles already in EarthRanger keep their subtype."
        ),
    )

    ui_global_options = GlobalUISchemaOptions(
        order=["run_on_schedule", "organisation_ids", "subject_type"],
    )

    @pydantic.root_validator(pre=True)
    def keep_the_earlier_single_organisation(cls, values):
        # Earlier versions saved one organisation as organisation_id. Keep that
        # scope until organisation_ids is saved, even empty, from the portal.
        # By key, not value: a saved 0 must be refused, not read as "every organisation"
        if isinstance(values, dict) and "organisation_ids" not in values and "organisation_id" in values:
            values = {**values, "organisation_ids": [values["organisation_id"]]}
        return values

    @pydantic.validator("organisation_ids", pre=True, always=True)
    def organisation_ids_are_unique(cls, value):
        if value in (None, "", []):
            return None
        if isinstance(value, (int, str)):
            value = [value]
        if not isinstance(value, (list, tuple)):
            raise ValueError("organisation IDs must be a list of whole numbers")
        ids = []
        for item in value:
            if isinstance(item, bool):
                raise ValueError("organisation IDs must be whole numbers")
            try:
                number = int(str(item).strip())
            except ValueError:
                raise ValueError("organisation IDs must be whole numbers")
            if number <= 0:
                raise ValueError("organisation IDs must be positive")
            if number not in ids:
                ids.append(number)
        return ids or None

    @pydantic.validator("subject_type", pre=True, always=True)
    def blank_subject_type_is_the_default(cls, value):
        # The portal saves a cleared field as "". EarthRanger's subtype values
        # are lowercase slugs, and it creates a missing one from the exact
        # value, so "Truck" would make a separate, unconfigured subtype.
        if value is None or (isinstance(value, str) and not value.strip()):
            return DEFAULT_SUBJECT_TYPE
        return value.strip().lower() if isinstance(value, str) else value
