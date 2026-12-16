# Building the image

CI (Jenkins), the ECR image and the deployment to dev and staging: [docs/CI_AND_DEPLOYMENT.md](docs/CI_AND_DEPLOYMENT.md).

## What a build does

1. `pip install -r requirements.lock.txt`: every third-party package at an exact
   version, downloaded from PyPI only. No `apt-get`, no `git`, no GitHub. This layer is only rebuilt when the lock file changes,
   and a BuildKit cache mount keeps downloaded packages on the build machine, so
   a rebuild re-downloads nothing that was downloaded before.
2. `COPY src`: the service runs from `/app/src` via `PYTHONPATH` and is not
   pip-installed, so a code change only rebuilds this small layer.

Measured on a dev machine: about 2-4 minutes for the very first build (depends on
the network), about 40 seconds when the lock changes with a warm pip cache, and
about 15 seconds for a code-only change. Avoid `--no-cache`: it also skips the
pip download cache and re-downloads everything.

The image is the same whoever builds it, so build it once (on a machine or CI
runner with a good connection), push it to the registry under an immutable tag
(for example the git commit), and let Rancher pull that tag. For code-only
changes the dependency layer is unchanged, so pushes and pulls only transfer the
small source layer. Do not build on the servers.

docker-compose builds the same `Dockerfile`. It needs BuildKit (the default in
current Docker) for the pip cache mount; `DOCKER_BUILDKIT=0` cannot build it.

The service does not depend on `openg2p-fastapi-common`: the small part it used
(app setup, `run`/`migrate` commands, `/ping`, error format, security headers) is
in `src/openg2p_farmer_profile_dedup/server.py`, with the same env names
(`COMMON_APP_HOST`, `COMMON_APP_PORT` (default 8000), `COMMON_WORKER_TYPE`,
`COMMON_OPENAPI_ROOT_PATH`, `COMMON_SECURITY_HEADERS_ENABLED`,
`COMMON_ERROR_RESPONSE_DEBUG`). Only `COMMON_WORKER_TYPE=local` is supported.

## Updating dependencies

Edit `pyproject.toml`, then regenerate the lock inside the same base image as
the Dockerfile, so versions match what the image gets:

```bash
docker run --rm -v "$PWD":/src -w /src python:3.12-slim-bookworm \
    python scripts/update_lock.py
```

FastAPI and SQLAlchemy are pinned in `pyproject.toml` on purpose; everything
else picks the newest releases available when you regenerate.
Review the diff of `requirements.lock.txt`, run the tests, then build.

## Run migrations once per schema release

Use the same image and service DB environment as the deployment in a one-off job:

```bash
python -m openg2p_farmer_profile_dedup.main migrate
```

This command now executes the service's real migration, commits on success, and
exits nonzero on failure. It does not start the background workers or HTTP server.
Migration runs regardless of SERVICE_DB_AUTO_MIGRATE. Configure the job separately
from the long-running deployment and wait for it to succeed before rolling out.

After the schema is provisioned, configure Rancher:

```env
COMMON_WORKER_TYPE=local
FARMER_DEDUP_SERVICE_DB_AUTO_MIGRATE=false
FARMER_DEDUP_DB_CONNECT_TIMEOUT_SECONDS=15
FARMER_DEDUP_DB_POOL_TIMEOUT_SECONDS=30
FARMER_DEDUP_MIGRATION_LOCK_TIMEOUT_SECONDS=10
FARMER_DEDUP_MIGRATION_STATEMENT_TIMEOUT_SECONDS=120
FARMER_DEDUP_MIGRATION_TIMEOUT_SECONDS=180
```

Automatic migration remains enabled by default for compatibility. Disabling it
does not validate the schema; /health is not a schema or worker-readiness check.
The defaults may be too short for building an index on a large existing table:
increase the statement and total budgets for the migration job as appropriate.
The total timeout uses cooperative async cancellation; cleanup may take extra time.
Migration lock/statement limits are transaction-local, not applied to normal
dedup/approval queries. Connection/pool timeouts apply to both application engines
using the supported asyncpg driver.

Logs now mark startup, migration connection acquisition, schema execution,
completion/failure, and shutdown with durations. Check these logs alongside pod
events to distinguish image pull time, migration waits, and probe failures.

Both images default COMMON_WORKER_TYPE to local (direct Uvicorn launch).
An explicit Rancher setting overrides the image default. Here local is a server
launch mode, not a development-environment switch.

An example startup probe for an application listening on 8001:

```yaml
startupProbe:
  httpGet:
    path: /health
    port: 8001
  periodSeconds: 5
  timeoutSeconds: 2
  failureThreshold: 40
```

Adapt to actual startup timings and port. No Rancher manifests or running
deployment settings are changed by this repository change.
