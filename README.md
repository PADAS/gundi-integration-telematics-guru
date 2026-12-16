# Telematics Guru Gundi Connector

Connects [Telematics Guru](https://telematics.guru), the asset tracking platform from Digital Matter, to the Gundi data integration platform. It forwards asset positions to conservation platforms such as EarthRanger, and can record asset readings back in Telematics Guru.

## What it does

Every 15 minutes the connector asks the Telematics Guru Client API for the latest position of each asset in an organisation, turns each position into a Gundi observation, and sends it to Gundi. It remembers the last position it sent for each asset, so an asset that has not reported since the previous run is not sent again.

| Action | Type | What it does |
|---|---|---|
| `auth` | Auth | Checks the username and password by requesting a token. |
| `pull_assets` | Pull, every 15 min | Sends the latest position of every asset in the organisation. |
| `pull_tagged_asset_locations` | Pull, every 15 min | Sends the latest position of every tagged (Bluetooth) asset in the organisation. |
| `push_reading` | Push | Records an odometer or run-hour reading for an asset in Telematics Guru. |

## Prerequisites

- **Telematics Guru account**: a username and password with access to the organisation. Two-factor authentication is not practical for scheduled runs; see the note on `otp` below.
- **Organisation ID**: the numeric ID of the organisation in Telematics Guru.
- **API server for your region**: Telematics Guru hosts accounts on regional servers. The default is `https://api-emea04.telematics.guru`; use the server that matches your account.
- **Gundi access**: an integration of this type configured in the Gundi Portal.
- **Python 3.10+** and **Docker** for local development.

## Configuration

These fields are set in the Gundi Portal.

### Auth action (`auth`)

| Field | Required | Default | Description |
|---|---|---|---|
| `username` | Yes | | Username of the Telematics Guru account. |
| `password` | Yes | | Password of the Telematics Guru account. Stored as a secret. |
| `base_url` | No | `https://api-emea04.telematics.guru` | API server for your region. |
| `otp` | No | | One-time password for accounts with two-factor authentication. It expires in seconds, so it only helps a manual credentials test. |

### Pull actions (`pull_assets`, `pull_tagged_asset_locations`)

| Field | Required | Default | Description |
|---|---|---|---|
| `organisation_id` | Yes | | ID of the Telematics Guru organisation to read from. |
| `subject_type` | No | `vehicle` | EarthRanger subject type given to the tracked assets. |

### Push action (`push_reading`)

No settings. The pushed data carries the reading:

| Field | Required | Description |
|---|---|---|
| `assetId` | Yes | Telematics Guru asset ID. |
| `timeUtc` | Yes | Time of the reading, in UTC. |
| `odometerReadingMeters` | No | Odometer reading in meters. |
| `runHourReadingSeconds` | No | Run-hour reading in seconds. |
| `createdUserId` | No | Telematics Guru user who took the reading. |

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `TELEMATICS_GURU_API_BASE_URL` | `https://api-emea04.telematics.guru` | API server used when an integration leaves `base_url` empty. |

The standard action runner variables (`GUNDI_API_BASE_URL`, `KEYCLOAK_*`, `REDIS_*`) are listed in `.env.example`.

## Data mapping

| Observation field | `pull_assets` (Asset) | `pull_tagged_asset_locations` (TaggedAssetDetailed) |
|---|---|---|
| `source` | `id` (it never changes, while `code` can be added or edited later) | `assetId` |
| `source_name` | `name`, or `code` when there is no name | `name` |
| `recorded_at` | `lastConnectedUtc` | `lastConnected` |
| `location` | `lastLatitude`, `lastLongitude` | `latitude`, `longitude` |
| `additional` | `code`, `speed_kmh`, `heading`, `in_trip` | `temperature`, `battery_voltage` |

A record with no source, no valid position, or no readable timestamp is skipped and counted in the action's result (`records_skipped`). Timestamps with no offset are read as UTC.

## Local development

### 1. Configure

```bash
cp local/.env.local.example local/.env.local
# Edit local/.env.local and set KEYCLOAK_CLIENT_SECRET (ask the Gundi team)
```

### 2. Install dependencies

```bash
python -m venv .venv && source .venv/bin/activate
pip install pip-tools
pip-compile --output-file=requirements.txt requirements-base.in requirements-dev.in requirements.in
pip install -r requirements.txt
```

This connector needs no packages beyond the template's; `requirements.in` is empty.

### 3. Run with Docker Compose

```bash
cd local
docker compose up --build
```

The API is at `http://localhost:8080` (interactive docs at `/docs`). See `local/LOCAL_DEVELOPMENT.md` for the details.

### 4. Run the tests

```bash
python -m pytest app/actions/tests
```

The connector's tests need no network and no Redis: the client is tested against a mock HTTP transport, and the handlers against a mocked client and state.

## Project structure

```
app/
├── actions/
│   ├── configurations.py   # Config models shown in the Gundi Portal
│   ├── handlers.py         # auth, pull_assets, pull_tagged_asset_locations, push_reading
│   └── tests/              # Tests for the handlers, client and transformers
├── services/
│   ├── client.py           # Telematics Guru API client (no Gundi imports)
│   └── transformers.py     # API records to Gundi observations
└── settings/
    └── integration.py      # TELEMATICS_GURU_API_BASE_URL
```

Everything else under `app/` comes from the [action runner template](https://github.com/PADAS/gundi-integration-action-runner) and should stay unchanged so template updates can be merged.

## Deployment

The service is built and deployed by the repository's GitHub workflows: a merge to `main` deploys to dev, and a `release-*` branch deploys to stage and production. Per-environment settings live in [gundi-integrations-v2-infra](https://github.com/PADAS/gundi-integrations-v2-infra).

## Troubleshooting

- **`valid_credentials: false` on the auth action**: the API rejected the username or password, or the account is on a different regional server. Check `base_url`.
- **A pull action reports `observations_sent: 0`**: no asset has reported a new position since the last run. `observations_unchanged` shows how many were held back for that reason.
- **`records_skipped` is high**: assets with no position yet, or records whose field names differ from the mapping above. Compare a raw API response with `app/services/transformers.py`.
- **To resend every position**: delete the action's state in Redis (key `integration_state.<integration_id>.<action_id>.no-source`).
