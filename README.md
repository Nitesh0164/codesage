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
   Give it a unique name and any homepage URL, leave the callback URL empty
   for now (sign-in adds one, see below),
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

### Sign in with GitHub (development)

`GET /auth/github/login` sends the browser to GitHub; GitHub sends it back
to `GET /auth/github/callback`. CodeSage then knows which GitHub account is
in front of it. It never sees a password.

```text
browser  -> /auth/github/login?next=/some/page
            one-time state + PKCE secret stored in Redis (10 minutes)
         <- 302 to github.com, plus a short-lived HttpOnly cookie
browser  -> GitHub (sign in, approve)
browser  -> /auth/github/callback?code=...&state=...
            state read and deleted in one step; cookie compared
            code + client secret + PKCE secret -> user token (server to server)
            GET /user -> id and login
            user, encrypted tokens and session written in one transaction
         <- 302 to /some/page, sign-in cookie removed, session cookie set
```

What protects it:

- **State, once, for ten minutes.** Redis keeps only a hash of the state
  and deletes the entry in the same step that reads it, so a callback link
  works a single time.
- **The same browser.** A cookie marks the browser that started the
  sign-in; a callback from any other browser is refused. That stops a
  forged link from signing a victim in as somebody else. The cookie is
  HttpOnly everywhere and `Secure` with the `__Host-` prefix wherever the
  address is https, and always in production.
- **Server-side exchange.** The client secret and the code travel in a
  request body from the API to GitHub, never in a URL. PKCE is used on top.
- **Fixed redirects.** The callback URL comes from `APP_BASE_URL`, never
  from a request header. `next` must be a plain path on CodeSage: other
  sites, backslashes, control characters and encoded forms of them (also
  encoded several times) are replaced by `/`.
- **Nothing in the logs** but the numeric GitHub user id and a fixed word
  for the outcome: no code, state, cookie value, secret or token.

A sign-in that fails ends on `/login?error=<word>`, where the word is one
of `state_invalid`, `access_denied`, `github_error`, `unavailable`.

Limits for now:

- **Local only.** The sign-in routes, `/api/v1/me` and `/auth/logout`
  answer 404 in production and for any `APP_BASE_URL` that is not this
  machine. They are open to anyone who can reach them and each sign-in
  writes to Redis and PostgreSQL, so rate limiting must exist before they
  are exposed.
- The stored GitHub tokens are used and renewed by the access sync
  (see "Repository access" below), never by a route.
- One sign-in at a time per browser: starting a second one replaces the
  cookie of the first.

Setup, on the page of your development GitHub App:

1. **Callback URL**: `http://127.0.0.1:5174/auth/github/callback`
   (`uv run poe github-check` prints the exact value for your settings).
2. Leave **Expire user authorization tokens** on, and leave **Request user
   authorization (OAuth) during installation** and **Enable Device Flow**
   off.
3. **Client secrets**: generate one and put it into `.env` as
   `GITHUB_APP_CLIENT_SECRET`. GitHub shows it once. Keep `APP_BASE_URL`
   at `http://127.0.0.1:5174`.
4. **Encryption key**: run `uv run poe new-encryption-key` and put the
   printed key into `.env` as `TOKEN_ENCRYPTION_KEYS`. Without it sign-in
   answers 503, because the tokens could not be stored safely.

```powershell
Set-Location backend
uv run poe up
uv run poe db-upgrade          # once, and after each new migration
uv run poe dev                 # terminal 1: the API on 8100
Set-Location ..\frontend
npm.cmd run dev                # terminal 2: the frontend on 5174
```

Then open `http://127.0.0.1:5174/auth/github/login` in the browser. The
frontend dev server passes `/auth` and `/api` on to the API, so pages, API
and sign-in share one address, as they will behind Caddy. Use `127.0.0.1`,
not `localhost`: a cookie belongs to one host name.

### Users, sessions and stored tokens (development)

A confirmed sign-in is written down in **one database transaction**: the
user row is created or updated, the GitHub tokens are stored encrypted, the
session this browser had before is ended, a new session is created, and
sessions over the limit are ended. If any step fails, none of it happened
and the browser lands on `/login?error=unavailable` without a cookie.

| Route | Answer |
|---|---|
| `GET /api/v1/me` | 200 with the user, the session's end time and the CSRF token; 401 when not signed in |
| `POST /auth/logout` | 204; the session is ended on the server and the cookie removed |

**Sessions**

- The cookie (`codesage_session`, or `__Host-codesage_session` with `Secure`
  over https) holds 32 random bytes. It is HttpOnly and `SameSite=Lax`. The
  database stores only the SHA-256 hash of the token, so a copy of the
  database signs nobody in.
- A session ends 7 days after sign-in (`SESSION_MAX_AGE_HOURS`), after 24
  hours without use (`SESSION_IDLE_HOURS`), at logout, or when the same
  browser signs in again. Every sign-in gets a new token.
- At most 10 sessions per user; an eleventh ends the oldest. The limit
  holds when sign-ins arrive at the same moment: each one first locks the
  user's row, so they run one after the other.
- Logout ends the session, not the account: the stored GitHub tokens stay
  for the next sign-in. A user without any live session is not synced.
- If the database cannot be reached, `/api/v1/me` answers 503, not 401, so
  a short outage does not look like "you were signed out".

**CSRF**

Every request with a session that can change something (any method except
GET, HEAD, OPTIONS) is checked in the one dependency that turns the cookie
into a user, so no route can skip it:

1. an `Origin` header, if present, must equal `APP_BASE_URL`;
2. `Sec-Fetch-Site: cross-site` is refused;
3. the header `X-CSRF-Token` must carry the token from `/api/v1/me`,
   compared in constant time.

The token is an HMAC of the session token. Nothing extra is stored, it is
different for every session, and it cannot be turned back into the session
token. It is accepted only in the header, never in a query string, form
field or cookie: another site can make a browser send those, but not a
custom header. A refused request answers 403 `csrf_failed` and changes
nothing. A logout without a valid session answers 204 and leaves the
cookie alone, so a forged request cannot sign anyone out.

`/api/v1/me` and every error answer carry `Cache-Control: no-store`.

**Stored tokens and key rotation**

GitHub access and refresh tokens are encrypted with Fernet (AES-128-CBC
plus HMAC-SHA256) before they reach PostgreSQL. Each value is bound to its
user and its purpose: a ciphertext copied into another user's row, or from
the refresh column into the access column, does not open. No API returns a
token, and no log line contains one.

`TOKEN_ENCRYPTION_KEYS` holds one key or several, separated by commas. The
**first** key encrypts; **all** keys can decrypt. To replace a key:

```powershell
Set-Location backend
uv run poe new-encryption-key      # 1. prints a new key
# 2. In .env put it FIRST: TOKEN_ENCRYPTION_KEYS=<new>,<old>
#    then restart the API and the worker.
uv run poe rotate-encryption-keys  # 3. re-encrypts every row with <new>
# 4. In .env remove <old>: TOKEN_ENCRYPTION_KEYS=<new>   and restart again.
```

The rotation command prints counts only, works page by page (each page is
one transaction), and can be run again at any time. Removing a key before
step 3 makes the rows written with it unreadable: those users simply have
to sign in again. Keep the key out of the repository and out of chats; if
it leaks, rotate it.

A worker job deletes sessions that ended more than 7 days ago, once an
hour.

### Repository access (development)

Which repositories a signed-in user may see is **copied from GitHub**, never
decided by CodeSage: a row in `repo_access` says "this user has this
permission on this repository, as GitHub reported at this time". Nothing in
CodeSage can grant access; it can only repeat what GitHub said, and only for
a while.

**The sync** (a worker job, per user)

1. Get a working GitHub token for the user (renewing it first if it expires
   within 5 minutes).
2. Ask GitHub, with the user's own token: `GET /user/installations`, then
   `GET /user/installations/{id}/repositories` for every installation
   CodeSage knows and that is not suspended. Each repository carries the
   user's permission flags; the highest one is kept (`read`, `triage`,
   `write`, `maintain`, `admin`).
3. In **one transaction** replace the user's rows with that answer and note
   the time the sync *started*.

A sync runs right after sign-in, then every `ACCESS_SYNC_INTERVAL_MINUTES`
(15) while the user has a live session, and soon after an installation
event that the user caused. A job every minute (`dispatch_access_syncs`)
queues what is due; the request itself lives in PostgreSQL, so an emptied
Redis loses nothing.

**Fail closed**

- A user's rows count only while their last *complete* sync is younger than
  `ACCESS_MAX_AGE_MINUTES` (45). When GitHub cannot be reached, the old
  answer keeps counting until it is too old, then counts for nothing. The
  dispatcher also deletes rows that old.
- A row counts only if it was written by the user's latest sync, its
  repository still belongs to the installation it was listed under, and
  that installation is neither suspended nor uninstalled.
- Uninstalling or suspending the App, or removing repositories from it,
  deletes the affected rows of **all** users in the same transaction as the
  webhook event. Nobody waits for a sync to lose access.
- A sync that was started before a newer change (another sync finished, the
  user signed in again, the tokens were renewed or deleted) is thrown away.
  An old job can therefore never write back what was taken away since.
- A listing that is incomplete, too large (more than 40 requests or 90
  seconds), or interrupted stores nothing.

**GitHub's rate limit.** The client never sleeps and retries. A rate-limited
sync stops, stores nothing and is not tried again before the time GitHub
asked for (at least 1 minute, at most 1 hour; other failures: 2 minutes).
A queued job checks again **when it starts** whether the user is still due,
with the same rule the dispatcher uses. A job queued twice, or queued by a
sign-in during a waiting time, therefore never reaches GitHub early.

**Token renewal.** An access token lives 8 hours, a refresh token 6 months,
and a refresh token works **once**. Two jobs renewing at the same moment
would make the second one fail and look like a revoked user, so a renewal
takes the user's row lock first, checks again whether another job already
renewed, and only then sends the one request. It is never retried.

**When access ends**

| What happened | What CodeSage does |
|---|---|
| The user revoked the App at GitHub (`github_app_authorization` event) | deletes the stored tokens and the user's access rows, ends **all** their sessions |
| GitHub answers 401 to the user's token | the same |
| GitHub says the refresh token is dead, or the tokens expired with nothing to renew them | the same |
| GitHub is down, rate limited, or answers something unexpected | nothing is deleted; the rows age |

The account row stays; signing in again starts from zero access until the
next sync.

**Looking at it**

```powershell
Set-Location backend
uv run poe access-check                            # ids, times and counts; changes nothing
uv run poe access-check --sync <user id>           # one sync now (asks the real GitHub)
uv run poe access-check --refresh <user id>        # renew the tokens now (real GitHub)
uv run poe access-check --revoke-event <GitHub id> # signed synthetic "revoked" event to the local API
uv run poe access-check --record-installations <user id>
```

The last one is a development aid. Real webhook delivery is switched off, so
CodeSage never hears that the App was installed anywhere. It asks GitHub for
the user's installations and sends each to the local API as the signed
`installation` event GitHub would have delivered. It only runs against a
loopback address. The command prints ids and counts, never a token, a login
or a repository name. `GET /api/v1/me` shows `access_synced_at`.

Known limits: a collaborator removed at GitHub keeps their rows until the
next sync (up to 15 minutes, 45 if GitHub is unreachable); after an
installation event only the user who caused it is synced at once, the
others within 15 minutes; a user with more repositories than fit in one
sync's request budget gets no access.

### Repositories and administrators (development)

Two groups of routes read what the access sync stored. Like `/api/v1/me`
they exist only where sign-in is allowed (this machine), until rate
limiting is built.

| Route | For | Answer |
|-------|-----|--------|
| `GET /api/v1/repos` | a signed-in user | their own repositories, with their role; `?limit=` (1-100, default 50) and `?after=` |
| `GET /api/v1/repos/{repo_id}` | a signed-in user | one of them (`repo_id` is CodeSage's id, not GitHub's) |
| `GET /api/v1/admin/repositories` | an administrator | every repository of every account |
| `GET /api/v1/admin/audit-log` | an administrator | what administrators did, newest first; `?before=` |

**One rule for users: `require_repo_access(user, repo_id, min_permission)`.**
It answers 404 for all of these, with the same text: no such repository,
somebody else's repository, access not confirmed with GitHub recently
enough (`ACCESS_MAX_AGE_MINUTES`), repository removed, installation
suspended or uninstalled, role too low. The reason is in the log
(`repo_access_denied`, ids only).

How it cannot be skipped or outrun:

- The check returns a **grant**. The functions that read a repository take
  the grant, not an id, so there is no way to read without having checked.
- The check **locks the user's access row** (`SELECT ... FOR SHARE`) before
  it looks. A revocation, an uninstall or a sync that lowers the role has
  to change that row and waits until the request is finished.
- A grant is tied to **its database transaction**. Kept and used later, it
  is refused.
- Every read repeats the access conditions in its own statement.

**Administrators** are the GitHub accounts listed in `ADMIN_GITHUB_IDS`
(numeric ids, comma-separated, in `.env`). Nothing else makes one: there is
no admin column and no route that grants it. Restart the API after
changing the list.

- All `/api/v1/admin` routes share one dependency. It checks the list,
  writes one row to `audit_log` and only then lets the route run. If the
  row cannot be written the answer is 503 and nothing happens.
- Everybody else gets 404 for every address and method under
  `/api/v1/admin`, existing or not.
- `audit_log` holds ids and fixed names (who, which action, which route,
  which request). It is append-only: the database refuses `UPDATE` and
  `DELETE` on it with a trigger.
- No admin answer contains a token, a session or a key.
- `GET /api/v1/me` has `is_admin`, for showing the admin menu. It grants
  nothing.

Known limits:

- A refusal still tells the caller the time it took. "No row" is answered
  one query sooner than "a row that does not count"; both are about the
  caller's OWN access, never about somebody else's repository.
- A signed-in user's `POST` without the CSRF header gets 403 everywhere,
  also under `/api/v1/admin`.
- `TRUNCATE` and dropping the table are not covered by the trigger; the
  application's database user owns the table.
- Refused admin attempts are in the application log
  (`admin_access_denied`), not in `audit_log`.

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
| `0003` | `users`, `user_credentials`, `sessions` |
| `0004` | `repo_access`; three sync timestamps on `users` |
| `0005` | `audit_log`, with the trigger that makes it append-only |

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
uv run poe test-isolation   # only the tenant isolation suite (see below)
uv run poe test-down   # remove both test services (their data disappears)
```

Without the test services, the tests that need them fail with a message
that names `uv run poe test-up`. They are never skipped silently.

#### The tenant isolation suite

`backend/tests/test_isolation_*.py` ask one question of the whole API: can
anybody ever see or change something that is not theirs?

- **The world** (`backend/tests/support/isolation.py`): two installations,
  five repositories (one of them shared by two users with different roles),
  four signed-in people (one an administrator, one with access to nothing)
  and a visitor. It is built through the real code paths, and the sessions
  are real rows looked up by the real session service.
- **The model**: a few dictionaries that say what should be visible. Every
  event (a sync, a suspension, a moved repository, a revocation, time
  passing) is applied to the database and to the model; then every actor
  asks every address and the answers are compared.
- **The route table** (`ROUTES`): one rule per address and method. A route
  the app serves that has no rule fails the suite, so **a new endpoint needs
  a line there** that says who may call it and, for a repository route,
  which permission it needs.
- **Reproducible**: the clock is moved by hand and the random sequences of
  events come from ten fixed seeds. A failure names its seed and the events
  so far; running the test again gives the same failure.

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
