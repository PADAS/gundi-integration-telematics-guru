# Telematics Guru Gundi Connector

Connects [Telematics Guru](https://telematics.guru), the vehicle and asset tracking platform from Digital Matter, to the Gundi data integration platform. It sends vehicle positions to conservation platforms such as EarthRanger. Tracking companies such as EzyTrack run their customers' accounts on it.

It replaces Gundi v1's EzyTrack integration, which read the same API, and sends the same fields, so migrated connections keep their EarthRanger sources.

## What it does

Every 2 minutes (as v1 did) the connector asks Telematics Guru for the latest position of every vehicle in the account's organisations, turns each one into a Gundi observation, and sends it to Gundi. It remembers the last position it sent for each vehicle, so a vehicle that hasn't moved or reported since the previous run isn't sent again.

| Action | Portal name | What it does |
|---|---|---|
| `auth` | Check Telematics Guru sign-in | Signs in with the username and password and lists the organisations the account can see. Wrong credentials give `valid_credentials: false`; Telematics Guru being down fails the check with that reason instead. It tries once and waits at most 10 seconds, since someone is waiting for the answer. |
| `pull_assets` | Get vehicle positions | Every 2 minutes, sends each vehicle's latest position when it changed. |

## Prerequisites

- **Telematics Guru account**: a username and password of an account that sees the vehicles. Accounts with two-factor sign-in can't be used for scheduled runs.
- **API address**: the regional server the account is on. The default is `https://api-emea04.telematics.guru`, where every v1 EzyTrack connection is.
- **Gundi access**: a connection of this type set up in the Gundi Portal.
- **Python 3.10+** and **Docker** for local development.

## Configuration

These fields are set in the Gundi Portal.

### Sign-in (`auth`)

| Field | Required | Default | Description |
|---|---|---|---|
| `username` | Yes | | Username of the Telematics Guru account. |
| `password` | Yes | | Password of the Telematics Guru account. Stored as a secret. |
| `base_url` | No | `https://api-emea04.telematics.guru`, or the `TELEMATICS_GURU_API_BASE_URL` environment variable when set | API address. A pasted full URL is cut back to its server. Credentials are only ever sent to `https://*.telematics.guru`. |

### Get vehicle positions (`pull_assets`)

| Field | Required | Default | Description |
|---|---|---|---|
| `organisation_ids` | No | every organisation the account sees | Telematics Guru organisations to read. The sign-in check lists them with their IDs. A connection saved earlier with a single `organisation_id` keeps reading only that organisation until this field is saved. |
| `subject_type` | No | `truck` | EarthRanger subject subtype for vehicles seen for the first time. |

## Data mapping

Each vehicle (`GET /v1/organisation/{id}/asset`) becomes one observation, with the fields v1 sent:

| Observation field | From | Notes |
|---|---|---|
| `source` | `id` | Never changes, as v1's `device_id`. |
| `source_name` | `name` | The id when there is no name. |
| `type` | `assetTypeId` | As v1; `tracking-device` when there is none. |
| `subject_type` | `subject_type` setting | v1 took it from the device group. |
| `recorded_at` | `lastConnectedUtc` | Read as UTC. |
| `location` | `lastLatitude`, `lastLongitude` | |
| `additional` | `speedKmH`, `heading`, `statusHumanized` | Same names as v1; empty values left out. |

A vehicle with no position (or 0,0), no id, or no readable time, or with a time before 2000 or more than a day ahead, is skipped and counted in the result (`vehicles_without_position`).

## Activity log

- A run logs one completion event with its counts; nothing is logged when it starts.
- When some organisations fail and others work, one warning names them, at most once a day while it keeps happening.
- When nothing comes through, the run fails with the reason in plain words and Gundi retries it. Credentials and tokens never appear in logs or messages.

## Local development

### 1. Configure

```bash
cp local/.env.local.example local/.env.local
# Edit local/.env.local and set GUNDI_OAUTH_CLIENT_SECRET (ask the Gundi team)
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
│   ├── client.py           # Telematics Guru API client (no Gundi imports)
│   ├── configurations.py   # Config models shown in the Gundi Portal
│   ├── handlers.py         # auth, pull_assets
│   ├── transformers.py     # Vehicles to Gundi observations
│   └── tests/              # Tests for the handlers, client and transformers
```

`app/actions/core.py` and `app/services/self_registration.py` add one thing to the template: the `@action_description` annotation, which sets the text shown for each action in the portal. Everything else under `app/` comes from the [action runner template](https://github.com/PADAS/gundi-integration-action-runner) and should stay unchanged so template updates can be merged.

## Register the integration type

```bash
python -m app.register --slug telematics_guru --name "Telematics Guru" \
  --description "Patrol and support vehicle locations from Telematics Guru."
```

The description matches the wording of the EzyTrack entry on earthranger.com/integrations. With `REGISTER_ON_START`, set `INTEGRATION_TYPE_SLUG`, `INTEGRATION_TYPE_NAME` and `INTEGRATION_TYPE_DESCRIPTION` to the same values.

## Deployment

The service is built and deployed by the repository's GitHub workflows: a merge to `main` deploys to dev, and a `release-*` branch deploys to stage and production. Per-environment settings live in [gundi-integrations-v2-infra](https://github.com/PADAS/gundi-integrations-v2-infra).

## Troubleshooting

- **The sign-in check says `valid_credentials: false`**: Telematics Guru refused the username or password, or the API address isn't a Telematics Guru server.
- **The sign-in check fails with "Could not reach the provider"**: Telematics Guru didn't answer within 10 seconds; the credentials weren't checked. Try again later, or check the API address.
- **`observations_sent: 0`**: no vehicle reported a new position since the last run; `positions_unchanged` counts them.
- **`organisations_failed` lists an organisation**: the account can't see it, or Telematics Guru failed for it. Leave `organisation_ids` empty to read only what the account sees.
- **To resend every position**: delete the action's state in Redis (key `integration_state.<integration_id>.pull_assets.no-source`).
