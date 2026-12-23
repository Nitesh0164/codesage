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
PostgreSQL 55433.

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

### Tests, coverage and the test database

Tests that need PostgreSQL use a throwaway database of their own: the
container `codesage_postgres_test` on 127.0.0.1:55433, defined in
`backend/docker-compose.test.yml`. It is a separate Compose project
(`codesage_test`), keeps its data in memory only, mounts no volume and reads
no `.env`. Its credentials are labelled dummy values. The test fixtures
refuse every other database, including the development one on 55432.

```powershell
Set-Location backend
uv run poe test-up     # start the test database and wait until healthy
uv run poe test        # all tests
uv run poe test-cov    # all tests + coverage report; fails below 80%
uv run poe test-unit   # only the tests that need no database
uv run poe test-down   # remove the test database (its data disappears)
```

Without the test database, the database tests fail with a message that
names `uv run poe test-up`. They are never skipped silently.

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
