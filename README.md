# OpenG2P Farmer Profile Dedup Service

Standalone FastAPI service for farmer-profile national ID deduplication.

The service:

- fetches pending `UID`, `FAN`, and `RID` values directly from the farmer profile database
- treats farmers without a profile image as pending for NIDP processing
- sends IDs never sent to NIDP first; IDs already tried are resent only after a
  configurable wait (see "Fetch queue and retries")
- calls the NIDP/Fayda `getDataById` API
- updates `g2p_reg_id` and selected `res_partner` fields directly in the farmer profile database
- stores NIDP processing status, response status, ID status, descriptions, and updated-field summaries in the service database
- can run national-ID deduplication continuously in the background
- can run post-dedup farmer approval continuously in the background
- stores persistent run/chunk/item logs in service tables

This package is intentionally separate from the Odoo registry REST API flow.

## Configuration

Copy the example file and fill it in:

```bash
cp .env.example .env
```

Important settings:

```env
COMMON_APP_HOST=0.0.0.0
COMMON_APP_PORT=8001

FARMER_DEDUP_DB_HOSTNAME=<farmer-profile-db-host>
FARMER_DEDUP_DB_PORT=5432
FARMER_DEDUP_DB_NAME=<farmer-profile-db>
FARMER_DEDUP_DB_USERNAME=<db-user>
FARMER_DEDUP_DB_PASSWORD=<db-password>

FARMER_DEDUP_NIDP_GET_DATA_BY_ID_URL=<nidp-url>/getDataById
FARMER_DEDUP_MOCK_NIDP_ENABLED=false

FARMER_DEDUP_BACKGROUND_ENABLED=true
FARMER_DEDUP_DRY_RUN=false
FARMER_DEDUP_FETCH_LIMIT=1000
FARMER_DEDUP_CHUNK_LIMIT=10
FARMER_DEDUP_INTERVAL_SECONDS=300

FARMER_DEDUP_APPROVAL_BACKGROUND_ENABLED=true
FARMER_DEDUP_APPROVAL_DRY_RUN=false
FARMER_DEDUP_APPROVAL_INTERVAL_SECONDS=300
```

For local seeded pipeline testing only, restrict the workers to seeded records:

```env
FARMER_DEDUP_PARTNER_UNIQUE_ID_PREFIX=LOCAL-FAYDA-PIPELINE
```

Leave `FARMER_DEDUP_PARTNER_UNIQUE_ID_PREFIX` empty in production unless you intentionally want to process only a subset.

## Fetch queue and retries

The service records every NIDP attempt on the farmer's ID row itself
(`g2p_reg_id.fayda_response_status`, `g2p_reg_id.fayda_processed` and
`write_date`), so the `g2p_ati` module must be installed in the farmer DB. The
service refuses to run if those columns are missing.

Each run fills its `FETCH_LIMIT` batch in two passes:

1. **Never tried** IDs (`fayda_response_status` is empty), in `g2p_reg_id.id` order.
2. **Due for a retry** IDs, only to fill the remaining room:
   - farmer still has no photo after a valid/no-status result: after
     `FARMER_DEDUP_RETRY_AFTER_HOURS` (default 24)
   - NIDP said invalid: after `FARMER_DEDUP_INVALID_RETRY_AFTER_HOURS` (default 168),
     and only when `FARMER_DEDUP_RERUN_INVALID_RECORDS=true`

Each pass remembers where it stopped and continues from there next run, starting
over from the beginning once it reaches the end. This keeps fetches fast on large
tables without extra indexes. The position is kept in memory, so a restart begins
from the start again.

While a run fills its whole batch, the next run starts after
`FARMER_DEDUP_BACKLOG_INTERVAL_SECONDS` (default 0) instead of
`FARMER_DEDUP_INTERVAL_SECONDS`. Dry runs, failed runs and runs where every NIDP
chunk failed always wait the normal interval.

IDs with `status = 'invalid'` always count as tried (only NIDP answers set it).
`status = 'valid'` does not: new/pending records default to it.

### First deploy of the retry queue

Older versions of this service did not write `fayda_response_status`, so IDs
they already sent (and whose farmer still has no photo) look like new pending
records. Copy those past attempts from the service log first, so the first sweep
only sends genuinely new IDs:

```bash
python -m openg2p_farmer_profile_dedup.backfill            # report only: counts + sample reg_ids
python -m openg2p_farmer_profile_dedup.backfill --apply    # write, committed per batch
```

It only fills `fayda_response_status`/`fayda_processed` where they are empty, on
rows of farmers without a photo, and never changes `write_date`, values or
statuses. Safe to re-run. Run it with the background worker stopped
(`FARMER_DEDUP_BACKGROUND_ENABLED=false`) or before starting the new version.

With `DRY_RUN=false` and `image_1920` in `FARMER_DEDUP_REQUIRED_UPDATE_FIELDS`,
`FARMER_DEDUP_ODOO_FILESTORE_DIR` must be an existing, writable directory, or the
service will not start: without it photos are never saved.

## Gen 2 registry retries

Retries the Gen 2 farmers the registry could not verify with Fayda
(`fayda_validated` is not true). Records with `BAD_FORMAT` are not retried.

| Farmer | How the result is written |
|---|---|
| Pending intake | Directly in the registry database, in `g2p_intake_form_farmers` |
| Approved farmer | Change request through the partner API |

Set `FARMER_DEDUP_GEN2_DB_DATASOURCE` to the registry database. The account
needs `UPDATE` on `g2p_intake_form_farmers`. Approved farmers also need the
partner API settings; see [the contract](docs/GEN2_PARTNER_API_CONTRACT.md).

Run once from the command line:

```bash
python -m openg2p_farmer_profile_dedup.gen2 --limit 20 --report report.csv           # dry run
python -m openg2p_farmer_profile_dedup.gen2 --limit 20 --report report.csv --write   # write
```

A dry run changes nothing, but it still sends the farmers' IDs to the configured
NIDP URL. The report masks ID numbers, keeping the last four digits.

To run it inside the service, set `FARMER_DEDUP_GEN2_BACKGROUND_ENABLED=true`.
The background worker always writes. Without partner API settings it retries
pending farmers only.

Each farmer and ID is retried at most `FARMER_DEDUP_GEN2_MAX_ATTEMPTS` times,
`FARMER_DEDUP_GEN2_RETRY_WAIT_HOURS` apart. Attempts are recorded in the
`gen2_fayda_retry` table of the service database. A Fayda photo for a pending
farmer is not written by this service; it is recorded there as `photo_owed`.

Change requests wait for staff unless `FARMER_DEDUP_GEN2_AUTO_APPROVE=true`,
which needs an approver rule for this service's account on every approval stage
in the registry.

All settings are listed in `.env.example`.

## Internal Mock NIDP

For local testing, the service can expose its own mock NIDP endpoint:

```env
FARMER_DEDUP_MOCK_NIDP_ENABLED=true
FARMER_DEDUP_NIDP_GET_DATA_BY_ID_URL=http://localhost:8001/mock/getDataById
```

The mock endpoint is:

```text
POST /mock/getDataById
```

It returns deterministic successful data for local seed UID values like:

```text
1000 0000 0001
...
1000 0000 0030
```

The mock is disabled by default. Keep `FARMER_DEDUP_MOCK_NIDP_ENABLED=false` in production.

## Persistent Logs

Set the `FARMER_DEDUP_SERVICE_DB_*` values to point to the service-owned database.
On startup, the service creates these tables when `FARMER_DEDUP_SERVICE_DB_AUTO_MIGRATE=true`:

- `farmer_dedup_run`
- `farmer_dedup_chunk`
- `farmer_dedup_item`
- `farmer_approval_run`
- `farmer_approval_item`

If `FARMER_DEDUP_SERVICE_DB_NAME` is empty, the service falls back to the main farmer profile DB connection.

## Docker

Build and run with Docker Compose:

```bash
docker compose up --build -d
```

Check logs:

```bash
docker compose logs -f farmer-profile-dedup
```

Check health:

```bash
curl http://localhost:8001/health
```

Check background worker status:

```bash
curl http://localhost:8001/national-id-dedup/status
curl http://localhost:8001/farmer-approval/status
```

Stop the service:

```bash
docker compose down
```

## Docker Build Dependencies

All Python dependencies are pinned in `requirements.lock.txt` and come from
PyPI only; the build needs no `git`, `apt-get` or GitHub access. The service does
not use `openg2p-fastapi-common` (see DEPLOYMENT.md). See DEPLOYMENT.md
("Updating dependencies") to change versions.

The Dockerfile needs BuildKit (the default builder in current Docker; it uses a
pip download cache between builds). Do not build with `DOCKER_BUILDKIT=0`.

## Production Deployment

1. Copy this repository to the production host or build/push the image from CI.
2. Create a production `.env` from `.env.example`.
3. Set `FARMER_DEDUP_DB_*` to the farmer profile PostgreSQL database.
4. Set `FARMER_DEDUP_SERVICE_DB_*` to the service log database. This can be the same DB at first, but a separate service DB is preferred.
5. Set `FARMER_DEDUP_NIDP_GET_DATA_BY_ID_URL` to the real NIDP endpoint.
6. Confirm `FARMER_DEDUP_DRY_RUN=false` only when you are ready to write updates.
7. Confirm `FARMER_DEDUP_APPROVAL_DRY_RUN=false` only when automatic approval should write `state='approved'`.
8. Start the service:

```bash
docker compose up -d
```

9. Watch logs and status endpoints:

```bash
docker compose logs -f farmer-profile-dedup
curl http://localhost:8001/national-id-dedup/status
curl http://localhost:8001/farmer-approval/status
```

When running in Docker, do not use `localhost` for Postgres or NIDP unless that dependency is inside the same container. Use the Docker service name, host IP, Kubernetes service DNS name, or production DNS name.

If `docker compose build` fails with a missing `docker-buildx` plugin, install
Docker Buildx (the legacy `DOCKER_BUILDKIT=0` builder can no longer build these
Dockerfiles).

## Manual Endpoints

Run one dedup cycle:

```bash
curl -X POST http://localhost:8001/national-id-dedup/run-once \
  -H 'Content-Type: application/json' \
  -d '{"limit": 10, "dry_run": true}'
```

Run one approval cycle:

```bash
curl -X POST http://localhost:8001/farmer-approval/run-once \
  -H 'Content-Type: application/json' \
  -d '{"limit": 10, "dry_run": true}'
```

## Post-Dedup Approval

The approval worker finds draft farmers whose service DB dedup log has at least
one configured ID type with:

```text
fayda_processed = true
fayda_response_status = PROCESSED
```

It then runs approval validations, computes:

```text
farmer_id = FR-<unique_id>
```

and directly updates `res_partner.state` to `approved` when all critical checks pass.

## Local Seeded Pipeline Test

Seed records into local Odoo:

```bash
cd /home/odoo-user/odoo-src/odoo
./odoo-bin shell -c debian/odoo.conf -d odoo_dev --no-http \
  < custom_addons/openg2p-farmer-profile-dedup/scripts/seed_local_pipeline_test_records.py
```

To seed a fresh second batch after the first 30 records:

```bash
cd /home/odoo-user/odoo-src/odoo
TEST_START_INDEX=31 TEST_COUNT=30 ./odoo-bin shell -c debian/odoo.conf -d odoo_dev --no-http \
  < custom_addons/openg2p-farmer-profile-dedup/scripts/seed_local_pipeline_test_records.py
```

If Odoo computes `farmer_id` during seeding, clear it before testing approval:

```bash
cd /home/odoo-user/odoo-src/odoo
TEST_START_INDEX=31 TEST_COUNT=30 ./odoo-bin shell -c debian/odoo.conf -d odoo_dev --no-http \
  < custom_addons/openg2p-farmer-profile-dedup/scripts/clear_seed_farmer_ids.py
```

Then run the service with:

```env
FARMER_DEDUP_MOCK_NIDP_ENABLED=true
FARMER_DEDUP_NIDP_GET_DATA_BY_ID_URL=http://localhost:8001/mock/getDataById
FARMER_DEDUP_PARTNER_UNIQUE_ID_PREFIX=LOCAL-FAYDA-PIPELINE
FARMER_DEDUP_FETCH_LIMIT=30
FARMER_DEDUP_APPROVAL_FETCH_LIMIT=30
FARMER_DEDUP_INTERVAL_SECONDS=30
FARMER_DEDUP_APPROVAL_INTERVAL_SECONDS=30
```

The seeded farmers are named:

```text
Seed Farmer 001
...
Seed Farmer 030
Seed Farmer 031
...
Seed Farmer 060
```

and have `unique_id` values:

```text
LOCAL-FAYDA-PIPELINE-001
...
LOCAL-FAYDA-PIPELINE-030
```
