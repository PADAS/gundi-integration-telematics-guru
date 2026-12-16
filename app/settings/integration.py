from app.settings.base import env

TELEMATICS_GURU_API_BASE_URL = env.str(
    "TELEMATICS_GURU_API_BASE_URL",
    "https://api-emea04.telematics.guru",
)
