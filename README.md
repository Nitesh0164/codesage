# CodeSage

AI code review for GitHub pull requests: static analysis plus an LLM agent,
with inline comments, generated pytest tests and a check run. A multi-user
GitHub App built as a portfolio demo, not a commercial SaaS.

> Status: under construction. Phase 0 (scaffold) is in progress. Nothing is
> deployed yet. See [PLAN.md](PLAN.md) for the roadmap and
> [NOTES.md](NOTES.md) for the build log.

## Principles

- **Consent first.** Reviews are off for every repository until its owner
  enables them and accepts that changed code is sent to OpenAI's API.
- **Hard budget guards.** No real OpenAI call is possible until atomic budget
  reservations are built and tested.
- **Least data.** Secrets are redacted and only changed hunks plus a bounded
  context window leave the server.
- **Sandboxed execution.** Generated tests run only for admin-approved demo
  repositories, in a network-isolated container.

## Repository layout

| Path             | Contents                                          |
|------------------|---------------------------------------------------|
| `backend/`       | Python 3.11 API and workers (FastAPI, src layout) |
| `frontend/`      | React 18 + Vite + TypeScript dashboard            |
| `sandbox-image/` | Container image that runs generated tests         |
| `egress-proxy/`  | Squid allowlist proxy for dependency installs     |
| `evals/`         | Evaluation cases and measured results             |
| `docs/`          | Security, privacy and runbook documents           |

## Local development (Windows, PowerShell)

Requirements: [uv](https://docs.astral.sh/uv/), Node.js 22.13 or newer,
Docker Desktop.

```powershell
# Backend
Set-Location backend
uv sync
uv run poe lint
uv run poe test

# Frontend
Set-Location ../frontend
npm.cmd install
npm.cmd run lint
npm.cmd test
npm.cmd run dev    # http://127.0.0.1:5174
```

Local ports: PostgreSQL 55432, Redis 56379, API 8100, frontend 5174, test
PostgreSQL 55433, test Redis 56380.

### Local infrastructure (PostgreSQL and Redis)

Both run in Docker under the Compose project `codesage`. Every container,
volume and network is named `codesage_*`, both databases listen on 127.0.0.1
only, and every service has a memory and CPU limit.

```powershell
# Once: create .env and set POSTGRES_PASSWORD and REDIS_PASSWORD
# (rules and a generator command are in .env.example).
Copy-Item .env.example .env

Set-Location backend
uv run poe up      # start both and wait until healthy
uv run poe ps      # show their state
uv run poe down    # stop and remove the containers; data volumes are kept
```

Never run `docker compose down -v`: it deletes the data volumes.

### Running the API

```powershell
Set-Location backend
uv run poe up      # PostgreSQL and Redis must be running for /ready
uv run poe dev     # http://127.0.0.1:8100, auto-reload, Ctrl+C to stop
```

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/health` | Liveness: the process is running. Checks nothing else. |
| `GET /api/v1/ready`  | Readiness: PostgreSQL and Redis answer. 503 if one does not. |
| `GET /api/docs`      | Interactive API docs (not served in production). |

Every response carries an `X-Request-ID` header, and every error has the
shape `{"error": {"code", "message", "request_id"}}`.

### GitHub App (development)

CodeSage authenticates to GitHub as a GitHub App: it signs a short-lived JWT
with the App's private key and exchanges it for an installation access
token, which is cached in Redis until shortly before it expires. Tokens with
different repository or permission scopes never share a cache entry.

1. On GitHub: Settings, Developer settings, GitHub Apps, **New GitHub App**.
   Give it a unique name and any homepage URL, leave the callback URL empty,
   untick **Webhook: Active**, set **Repository permissions: Metadata:
   Read-only** and nothing else, and choose **Only on this account**.
2. On the App's page, note the **Client ID**, then **Generate a private
   key**. Move the downloaded `.pem` file to a folder outside this
   repository that only your user can read. CodeSage refuses a key file
   inside the repository.
3. **Install App** on one test repository.
4. In `.env`, set `GITHUB_APP_CLIENT_ID` and `GITHUB_APP_PRIVATE_KEY_PATH`
   (absolute path, forward slashes).
5. Check it. The command prints names, ids and expiry times, never the key,
   the JWT or a token:

```powershell
Set-Location backend
uv run poe up            # the token cache needs Redis
uv run poe github-check
```

### GitHub webhooks (development)

`POST /webhooks/github` is where GitHub delivers events. Each request is
handled in a fixed order:

1. The body is read with a size limit (1 MiB by default; HTTP 413 above).
2. The `X-Hub-Signature-256` header is verified against the raw body with
   the shared secret, in constant time, before anything is parsed (401).
3. The delivery is recorded in PostgreSQL (table `webhook_deliveries`): its
   id, the event, the payload and a SHA-256 fingerprint of the payload. The
   delivery id is unique, so the database decides what an arrival is:
   - a new id: stored, answered `202 accepted`
   - the same id with the same body: `202 duplicate`, nothing changes
   - the same id with another body or event name: `409`, nothing changes
   - the database cannot be reached: `503`, so GitHub can redeliver
4. A job that carries the delivery id and nothing else is queued in Redis.
   If Redis is down the answer is still 202: the delivery is safe, and the
   worker finds it by itself.
5. The worker (a separate process) processes the delivery and removes the
   payload in the same transaction.

Only `installation`, `installation_repositories`,
`github_app_authorization` and `pull_request` are queued; every other event
is acknowledged and dropped. Payloads are never logged.

Real deliveries from GitHub stay switched off for now (the App's webhook is
inactive; GitHub needs a public URL). Local verification uses synthetic
requests that are built and signed on this machine:

```powershell
# Once: put a secret of at least 32 characters into .env as
# GITHUB_WEBHOOK_SECRET (generator command in .env.example).
Set-Location backend
uv run poe up              # PostgreSQL and Redis
uv run poe db-upgrade      # the tables (once, and after each new migration)
uv run poe dev             # terminal 1: the API
uv run poe webhook-check   # terminal 2: eight signed and unsigned requests
uv run poe worker          # terminal 2: runs the queued job; Ctrl+C to stop
```

#### How a delivery is processed

A delivery is `queued`, then `processed` or `dead`. One attempt is two
transactions:

1. **Start.** The worker locks the delivery's row if it is due, counts the
   attempt and pushes the due time into the future. Committed at once.
2. **Run.** The worker locks the row again, runs the handler, marks the
   delivery `processed` and removes the payload. One transaction: the
   handler's changes and the mark are committed together or not at all.

What follows from that:

- **Duplicate jobs are harmless.** Only one job can lock the row in step 1;
  any other finds nothing to start and uses up no attempt. A processed
  delivery is never processed again.
- **A failing handler is retried.** At most 5 attempts, with waits of 30
  seconds, 2 minutes, 10 minutes and 1 hour (at least; the worker looks
  once a minute). After the last attempt the delivery is `dead`. Only the
  class name of an error is stored, never its message.
- **A crashing worker loses nothing.** The database rolls its open
  transaction back, the delivery is still `queued`, and it becomes due
  again by itself. The attempt was counted before the handler started, so
  a delivery that kills the worker every time is given up as well.
- **Redis may lose everything.** It only holds pointers. When the worker
  starts, and then once a minute, a sweep queues a job for every delivery
  PostgreSQL says is due.
- **Payloads are short-lived.** A payload exists only while its delivery is
  `queued`, which the database enforces with a constraint. A delivery
  nobody processed within 24 hours is given up (`dead`, result `expired`)
  and its payload removed, so no payload is kept longer than that while a
  worker runs. Finished rows (ids and status only) are deleted after 30
  days.
- **A `dead` delivery can be redelivered** from GitHub with the same body.
  It is accepted again with fresh attempts and keeps the time of its first
  arrival.

```powershell
uv run poe deliveries   # counts per status and the newest deliveries
```

The report shows ids, event names, status words and attempt counts. It
never reads a payload and changes nothing.

Known limits:

- GitHub does not sign the delivery id header. A captured, validly signed
  body that is replayed with a new delivery id is accepted as a new
  delivery. For installation events the event clocks (below) make that
  harmless.
- Pings and events CodeSage does not handle are acknowledged and not
  recorded.
- The 24 hour limit is enforced by the worker's sweep. With no worker
  running, nothing is processed and nothing is removed; the report above
  shows how many deliveries are waiting past the limit.
- A retry waits for the next sweep, so "30 seconds" can be up to a minute
  and a half.

### Database migrations

The tables are created by numbered migration scripts (Alembic) in
`backend/src/app/migrations/versions/`, never from the models directly. The
connection comes from the same settings as the application, so there is no
database address in `backend/alembic.ini`.

```powershell
Set-Location backend
uv run poe db-upgrade   # apply all pending migrations (development database)
uv run poe db-current   # show which migration the database is at
```

| Migration | Creates |
|---|---|
| `0001` | `installations`, `repositories` |
| `0002` | `webhook_deliveries` |

Run `db-upgrade` once after cloning and again whenever a new migration
arrives. The tests migrate the throwaway test database themselves. There is
deliberately no task that undoes a migration; if you need it, from the
repository root: `uv run --project backend alembic --config
backend/alembic.ini downgrade -1` (this drops the tables of that migration
with their data).

### Installations and repositories

The worker keeps two tables in step with GitHub:

| Event / action | Effect |
|---|---|
| `installation` / `created` | The installation and its repositories are stored. |
| `installation` / `suspend`, `unsuspend` | `suspended_at` is set or cleared. |
| `installation` / `new_permissions_accepted` | Account data is refreshed. |
| `installation` / `deleted` | The installation is marked uninstalled, its repositories removed. |
| `installation_repositories` / `added`, `removed` | Repositories are stored or marked removed. |
| `github_app_authorization` / `revoked` | Noted in the log (users arrive in Phase 2). |

Rows are marked, never deleted. The rules:

- **Everything starts switched off.** A repository has `reviews_enabled`
  and `sandbox_approved`, both `false`. No event can switch either on. A
  repository that is removed, or that comes back under another installation,
  is switched off again.
- **Uninstalled is final.** GitHub gives a re-installation a new id, so no
  later event revives an uninstalled row.
- **Late events cannot restore access.** Each change carries a clock:
  GitHub's `updated_at` of the installation, then the time the delivery
  first reached CodeSage. A row only moves forward. Access is granted only
  by a strictly newer clock; on an exact tie the removal wins.
- **Duplicates change nothing.** The same event a second time is not newer
  than what is stored.
- **One transaction per event**, the same one that marks the delivery as
  processed. If anything fails, nothing of the event is stored and the
  delivery is tried again.
- **Cached GitHub tokens are dropped** when an installation is suspended or
  uninstalled, when its permissions change and when its repositories change.
  This happens inside that transaction, before the commit: if the cache
  cannot be reached, the event is rolled back and retried, so the database
  never says "suspended" while the cache still hands out the old token. A
  token that was requested from GitHub before the change and arrives after
  it is not cached either (each installation has an invalidation counter
  that a store must match).

To see all of this on your machine, with the API and the worker running:

```powershell
Set-Location backend
uv run poe installation-check
```

It plays one made-up installation through ten steps (install, duplicate,
add, remove, late events, suspend, unsuspend, permissions, uninstall),
looks into the database after each and deletes its records at the end:
the installation, its repositories and the delivery records of its events.
The ids it uses have nineteen digits, far above anything GitHub hands out,
and the cleanup deletes only rows that match them and the account name
`codesage-synthetic`.

Not handled yet: `repository` events (rename, visibility change, deletion),
so a stored name or `private` flag can be out of date; and installations
whose `created` payload is larger than the body limit (it is refused with
413).

### Tests, coverage and the test services

Tests that need PostgreSQL or Redis use throwaway services of their own,
defined in `backend/docker-compose.test.yml`: the containers
`codesage_postgres_test` on 127.0.0.1:55433 and `codesage_redis_test` on
127.0.0.1:56380. They are a separate Compose project (`codesage_test`), keep
their data in memory only, mount no volume and read no `.env`. Their
credentials are labelled dummy values. The test fixtures refuse every other
database and every other Redis, including the development ones on 55432 and
56379.

No test talks to the real GitHub: every outgoing HTTP request that a test did
not mock fails, and the key used for signing is generated in memory for each
test run.

```powershell
Set-Location backend
uv run poe test-up     # start both test services and wait until healthy
uv run poe test        # all tests
uv run poe test-cov    # all tests + coverage report; fails below 80%
uv run poe test-unit   # only the tests that need neither service
uv run poe test-down   # remove both test services (their data disappears)
```

Without the test services, the tests that need them fail with a message
that names `uv run poe test-up`. They are never skipped silently.

### Pre-commit hooks

```powershell
Set-Location backend
uv run poe hooks-install   # once per clone: installs the git hook
uv run poe hooks           # run every hook on every tracked file
```

On each commit the hooks refuse `.env`, key and certificate files, scan the
staged files for secrets (detect-secrets), check whitespace, line endings
and YAML/TOML syntax, and run ruff, mypy, ESLint and the TypeScript check
on the part of the repository that changed. Tests run in CI, not in a hook.

### Continuous integration

`.github/workflows/ci.yml` runs on every pull request and on pushes to
`main`, on free GitHub-hosted runners, with a read-only token and no
secrets:

| Job | What it checks |
|-----|----------------|
| `hygiene` | All pre-commit hygiene hooks and the secret scan, on every file. |
| `backend` | ruff, mypy, all tests against the test database, coverage gate. |
| `frontend` | ESLint, Vitest, type check and production build. |
| `arm64-build` | The backend image builds and imports on `linux/arm64`, the production CPU. |
