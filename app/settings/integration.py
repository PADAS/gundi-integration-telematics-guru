from app.settings.base import env

# The API address a connection uses when its own is left empty
TELEMATICS_GURU_API_BASE_URL = env.str("TELEMATICS_GURU_API_BASE_URL", "https://api-emea04.telematics.guru")

# The type's portal name and description come from INTEGRATION_TYPE_NAME and
# INTEGRATION_TYPE_DESCRIPTION (see README, "Register the integration type").
