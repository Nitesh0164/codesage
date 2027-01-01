# CodeSage

AI code review for GitHub pull requests: static analysis plus an LLM agent,
with inline comments, generated pytest tests and a check run. A multi-user
GitHub App built as a portfolio demo, not a commercial SaaS.

> Status: under construction. Nothing is deployed yet, and no real model has
> reviewed anything: everything so far was tested with simulated answers. See [PLAN.md](PLAN.md) for the roadmap and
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

## Measured quality

22 small cases in `evals/`, 17 known mistakes. Measured are ruff and bandit **without** the
AI: the line that a review by the model has to beat.

| Run | Model (effort) | Static context | Precision | Recall | Right line | False positives per PR (clean PRs) | Seconds p50 / p95 | Cost per PR | Measured |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| static-analysis-only | none | - | 86% (6/7, 95% CI 49% to 97%) | 35% (6/17, 95% CI 17% to 59%) | 100% (6/6, 95% CI 61% to 100%) | 0.05 (0.20) | 0.7 / 0.8 | $0 (no model) | 2027-01-01, 3e6c44a |

**The model itself is not measured yet.** That costs money and needs the owner. Few cases
mean wide intervals: see [evals/README.md](evals/README.md) for what the numbers do not say.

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
   Read-only**, **Contents: Read-only** (to read the changed files), **Pull
   requests: Read and write** (for comments) and **Checks: Read and write** (for
   the result at the commit) and nothing else, and choose **Only on this
   account**. An App that exists already needs the new permissions accepted once
   on its installation page.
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
  writes to Redis and PostgreSQL, so they stay local until
  the deployment names the proxy whose client addresses can be trusted
  (see "Rate limits").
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

Then open `http://127.0.0.1:5174` in the browser and sign in. The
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
they exist only where sign-in is allowed (this machine).


| Route | For | Answer |
|-------|-----|--------|
| `GET /api/v1/repos` | a signed-in user | their own repositories, with their role; `?limit=` (1-100, default 50) and `?after=` |
| `GET /api/v1/repos/{repo_id}` | a signed-in user | one of them (`repo_id` is CodeSage's id, not GitHub's) |
| `GET /api/v1/repos/{repo_id}/runs` | whoever can read the repository | its reviews, newest first; `?limit=` and `?before=` |
| `GET .../runs/{run_id}`, and `/findings`, `/tool-calls`, `/usage` under it | the same | one review, what it found, what the model looked at, what it did cost |
| `GET /api/v1/admin/repositories` | an administrator | every repository of every account |
| `GET /api/v1/admin/audit-log` | an administrator | what administrators did, newest first; `?before=`, `?changes_only=true` |
| more under `/api/v1/admin/` | an administrator | settings (AI, sandbox, new accounts), budgets, reservations, accounts, users; switches, lower limits, quotas, sandbox approvals, emergency stop |
| `GET /api/v1/usage` | a signed-in user | quota and spending of the own account |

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

### Consent to AI reviews (development)

A review sends changed code to OpenAI's API. That is allowed for a
repository only after one of its administrators accepted the consent text,
and only while that consent counts. **Every repository starts without
consent**: no event, no migration and no default gives one.

So far this exists: the text, the table, the rules, the routes to give
and withdraw consent, and the reviews switch with the one gate that every
later review has to pass. Pull request events are put to that gate, and the
ones that may not be reviewed are recorded (see "Pull request events" below).
The code for reviews is there, but nothing calls OpenAI: real calls are off,
and no price is in force.

**Two things, both needed.** Reviews may run for a repository only if

1. it has a consent that counts (below), **and**
2. an administrator switched its reviews on (`repositories.reviews_enabled`).

Consent alone switches nothing on. The switch alone is worth nothing.

| Piece | Where | What it does |
|---|---|---|
| The texts | `backend/src/app/core/consent_text.py` | Every version that was ever shown, in code. A test compares each one with a copy in `backend/tests/golden/`: a text that was shown is never edited, a change is a new version. |
| The setting | `CONSENT_TEXT_VERSION` (default `v1`) | Which text is shown, and the only one whose acceptance counts. CodeSage does not start with a version it has no text for. |
| The text route | `GET /api/v1/consent-text` | The current text as `{version, title, body}`, for signed-in users (this machine only, like `/api/v1/me`). |
| The consent routes | `GET`, `POST`, `DELETE /api/v1/repos/{repo_id}/consent` | Read a repository's consent, give it, withdraw it (see below). This machine only, like sign-in. |
| The live check | `backend/src/app/services/admin_check.py` | Asks GitHub, with the user's own token, whether they administer the repository right now. |
| The request limit | `CONSENT_CHECK_MAX_REQUESTS` (default `10`) | The most requests one such check may send to GitHub. |
| The reviews route | `PUT /api/v1/repos/{repo_id}/reviews` | Switches a repository's reviews on or off (see "The reviews switch" below). This machine only, like sign-in. |
| The gate | `reviews_allowed` in `backend/src/app/repositories/reviews.py` | The one condition "switch on AND a consent that counts for the current text". Every answer that shows `reviews_enabled`, and later every job, asks it. |
| The records | table `repo_consents` | One row per consent: repository, installation, who (our user id and GitHub's), text version, when; and when, why and by whom it ended. |

**When a consent counts.** One query decides it
(`active_consents` in `backend/src/app/repositories/consents.py`). All of
these must hold: not revoked; given for the text version that is
configured today, and that version is the one in force; given under the
installation the repository is in today; the repository is not removed, and
no event says that it was away, or the App suspended, since the consent
(`repositories.agreements_void_until`); the App is neither uninstalled nor
suspended.

**What ends a consent, for good.** Ended is final: the database refuses
to change a revoked row, and refuses to delete any row. A new consent is
always a new row.

**A new consent text is put into force by a person, and only forwards.**
The table `consent_text_activations` holds every version that was put into
force; the newest one is the text in force (`v1` from the start). A consent
counts only if it is for the configured version AND that version is in
force. To publish `v2`:

1. add the text to `consent_text.py` (and its golden copy) and deploy it;
2. stop the API and the worker, set `CONSENT_TEXT_VERSION=v2`, start both;
3. activate it: `uv run poe consent-text-activate v2`. This also ends every
   consent for an older text (`superseded`).

```powershell
uv run poe consent-text-activate       # only shows both versions
uv run poe consent-text-activate v2    # for good: v1 never counts again
```

Between 2 and 3 no consent counts and none can be given (503
`consent_text_not_in_force`), so reviews are off: that is the safe side. A
process that still runs with `v1` after step 3 finds no consent either, and
the database refuses to store one for it (trigger
`repo_consents_need_current_text`), whatever release it runs. Migration
`0010` cannot be undone once a newer text than `v1` is in force. Setting
`CONSENT_TEXT_VERSION` back to `v1` therefore brings nothing back; to
return to old wording, publish it as `v3`. Withdrawing always works.

| What happened | Recorded reason |
|---|---|
| An administrator withdrew it | `user` (with their user id) |
| A new text version was accepted | `superseded` |
| The repository was removed from the installation | `repository_removed` |
| The repository moved to another installation (transfer) | `repository_moved` |
| The App was suspended | `installation_suspended` |
| The App was uninstalled | `installation_ended` |

A repository that comes back (added again, transferred back, App installed
again) has **no** consent, and neither has any repository of an
installation whose suspension was lifted; an administrator has to give it
again. That also holds when GitHub's deliveries overtake each other: a
"suspend" that arrives after its own "unsuspend" still ends every consent
given before the suspension was lifted, and the "unsuspend" alone does too:
it proves the suspension. An "added" for a repository that is
here already proves that it was away: it ends every consent given before
that "added" was received, whether its "removed" is late or never comes. And
any event of ANOTHER installation that names the repository ("added",
"removed", "created", "deleted"), however late, ends the consents given
before it was received, although it no longer moves the repository. An
answer from GitHub that is older than such an event is refused as well (409,
"try again"), also if there was no consent to end. A new
`CONSENT_TEXT_VERSION` ends nothing in the table, and still switches every
repository off at once, because consents for the old text no longer count.

**Giving and withdrawing.** Every answer is the repository's consent as
the asker may see it: `{repository_id, active, current_text_version,
granted_at, granted_by_you, reviews_enabled, can_change}`. It never says
who else gave it. `reviews_enabled` is the gate's answer (both things
hold), not the stored switch.

| Request | Who | What it does |
|---|---|---|
| `GET .../consent` | anybody who may see the repository | The state. GitHub is not asked. |
| `POST .../consent` with `{"consent_text_version": "v1", "accepted": true}` | an administrator of the repository | Records the consent. Giving it twice keeps the first. |
| `DELETE .../consent` | an administrator of the repository | Ends the consent. Where there is none, nothing happens. |

Two things must **both** say `admin` before a consent changes:

1. what CodeSage has stored about the user (`repo_access`, at most
   `ACCESS_MAX_AGE_MINUTES` old), and
2. GitHub, asked at that moment with the user's own token (the
   repositories of the installation that the user can reach, with the
   user's permissions on each).

No database transaction is open while GitHub is asked. The stored
permission is checked before the question and again after it, in the
transaction that writes.

| GitHub's answer | Giving | Withdrawing |
|---|---|---|
| `admin` | consent is recorded | consent ends |
| a clear no: listed without `admin`, not listed, 403/404 for the installation, 401 for the stored token, or no token because the user's GitHub access ended | 404 | 404, **no fallback** |
| no answer: timeout, network error, 5xx, an unreadable answer, a rate limit | 503 (with `Retry-After` after a rate limit) | consent ends on the stored permission alone, and the withdrawal is written to `audit_log` |
| the question could not be asked properly: more repositories than the request limit covers, a stored token no configured key opens, a token refresh refused for a reason that is not the user's | 503 | 503, **no fallback** |

Why withdrawing is treated differently: it can only switch the sending of
code *off*. That must not depend on GitHub being reachable. Giving consent
switches it *on*, and never happens without GitHub's yes.

The withdrawal without GitHub's answer is recorded in the same transaction
that ends the consent (either both are stored or neither): action
`consent.withdraw_unverified.github_unavailable` or
`consent.withdraw_unverified.github_rate_limited`, the user, the
repository, the route and the request id.

After a clear no from GitHub, the stored row that said `admin` is deleted
and a sync is requested. So a second attempt a moment later, while GitHub
happens to be unreachable, finds nothing to fall back on.

**GitHub's answer is evidence with an age.** The data layer takes it only
as a sealed object issued by the live check, and refuses it (HTTP 409,
"try again") if it

- is older than 60 seconds, or from a clock ahead of ours;
- is about another user, another repository or another installation than
  the database shows at the moment of writing;
- (for giving) is from before the repository's consent was last ended by
  a withdrawal or by GitHub (removal, transfer, suspension, uninstall).

The last rule is what keeps a request that was already under way from
bringing back a consent that an administrator withdrew a moment ago.
Giving and withdrawing for one repository also take turns (a PostgreSQL
advisory lock per repository), so the comparison and the write cannot
interleave.

Other answers: 401 without a session; 403 `csrf_failed` for a change
without the `X-CSRF-Token` header; 404 for a repository the user may not
see or does not administer (the same answer as for one that does not
exist); 409 `consent_text_mismatch` if the accepted version is not exactly
the current one (reload the text); 422 for a body that is not exactly an
acceptance (`"accepted": 1` or `"true"` is not `true`; unknown fields are
refused). No answer may be stored by a browser (`Cache-Control: no-store`).

**The reviews switch.** `PUT /api/v1/repos/{repo_id}/reviews` with
`{"enabled": true}` or `{"enabled": false}`. The answer is the same state
object as above.

| Request | Needs | GitHub asked? |
|---|---|---|
| `{"enabled": true}` | a consent that counts, the stored `admin`, and GitHub's `admin` at that moment | yes (not if there is no consent, and not if the reviews are on already) |
| `{"enabled": false}` | the stored `admin` | never: switching off only stops processing and works while GitHub is down |

Answers of its own: 409 `consent_required` when there is no consent for
the current text (GitHub is not asked); 503 when GitHub cannot confirm a
switching on (there is **no fallback** for switching on); 422 for a body
that is not exactly one of the two above (`1`, `"true"` and unknown fields
are refused). Everything else as for the consent routes.

**Whatever ends a consent switches the reviews off, and nothing switches
them back on but a person.** This holds for every row of the table above:
a withdrawal, a removal, a transfer, a suspension, an uninstall, and a new
text being accepted (`superseded`). After any of them the repository needs
a consent that counts *and* a new `PUT ... {"enabled": true}`.

A new `CONSENT_TEXT_VERSION` works in two steps. The moment it is
configured, every repository shows `reviews_enabled: false`, because no
consent counts any more (nothing is written). When an administrator
accepts the new text, the old consent row is ended, which clears the
stored switch; the reviews stay off until they are switched on again.

The database keeps both halves of this by itself (migration `0008`),
whatever the code does:

- trigger `repositories_reviews_need_consent`: the switch cannot be turned
  on, by `INSERT` or `UPDATE`, for a repository without an unrevoked
  consent given under its present installation;
- trigger `repo_consents_revocation_disables_reviews`: when a consent row
  is revoked, the switch of its repository goes off in the same
  transaction.

These two do not look at the text version of a consent that is already
stored. That part is the gate's.

**A request that is older than a decision does not undo it.** Switching on
uses GitHub's answer under the same rules as giving consent (60 seconds,
same user, same place), and is refused with 409 "try again" if, since
GitHub was asked,

- any consent of the repository ended, for any reason (also `superseded`),
  or
- an administrator switched the reviews off. Every switching off records
  its moment (`repositories.reviews_disabled_at`), also when the reviews
  were off already; at the very same instant, the switching off wins.

Limits to know:

- While an installation event (removal, transfer, suspension, uninstall)
  is changing a repository, a withdrawal or a switch for it answers 409
  "The repository is being changed right now. Try again." A person's
  request never waits behind an event (that is what rules out deadlocks),
  and the event ends the consent and the reviews anyway.
- The lists (`GET /api/v1/repos`, `GET /api/v1/admin/repositories`) show
  the gate's answer too. Nothing shows the stored switch.
- An installation with more than `CONSENT_CHECK_MAX_REQUESTS` x 100
  repositories visible to the user cannot be verified: giving and
  withdrawing both answer 503 there. Raise the setting (up to 50).
- Somebody who was made administrator on GitHub a moment ago can give
  consent only after their next access sync (the stored permission must
  say so too). Somebody whose stored `admin` GitHub contradicts loses
  sight of the repository until their next sync.
- "Ended after GitHub was asked" compares times written by the API and by
  the worker: their clocks have to agree to well within a second.
- The consent routes exist on this machine only, like sign-in.
- After a suspension is lifted, reviews stay off for every repository of
  the installation until an administrator consents again and switches
  them on again, repository by repository.
- **Withdrawal stops new processing only.** Code that was already sent to
  OpenAI cannot be recalled; the consent text says so.
- **Secret detection is not guaranteed** (it is built in Phase 5); the
  consent text says that too.
- Consent given by somebody who later loses the `admin` role stays, until
  an administrator withdraws it.
- CodeSage knows only what GitHub's deliveries tell it. If a repository is
  transferred away and back and not one of those events is processed (none
  arrives, or each one is given up after five failed attempts), the earlier
  consent stays. One is enough, in any order.
  GitHub's documentation does not say which of these events a transfer
  sends to the installation that loses the repository, so this has to be
  tried with a real transfer before reviews run (step 5.1).
- When in doubt a consent ends. A very late event of an owner BEFORE the
  present one also ends a consent the present owner gave before it arrived;
  they have to give it again.
- `TRUNCATE` and dropping the table are not covered by the trigger; the
  application's database user owns the table.

### Money limits (development)

CodeSage has never called OpenAI. `app/llm/client.py` is the only door to a
model: it asks for both switches and the consent, measures the input, reserves
the money, sends once and settles. With `OPENAI_LIVE=false` it gives simulated
answers only. These are the tables that have to agree first.

| Table | Holds |
|---|---|
| `model_prices` | what a model costs per million tokens, from when on; append-only |
| `budget_periods` | limit, spent and reserved: per UTC day and month for everybody, per UTC month for each GitHub account |
| `budget_reservations` | the money set aside for one call, with the exact price row it was calculated with |
| `account_quotas` | reviews per day and month for an account (enforced from Phase 4.5 on) |
| `app_settings` | one row of switches: AI (off), sandbox (off), sign-ups (on), emergency stop |

**Amounts are exact.** `Decimal` in Python, `NUMERIC` in PostgreSQL, never a
float. Costs are rounded up and limits down.

**No price, no call.** No code and no migration contains a price. A person
reads it on OpenAI's page and enters it:

```powershell
uv run poe model-price                # the price in force, and the most a call can cost
uv run poe model-price add --help     # enter one; without --yes nothing is written
```

A price is never changed, only followed by a newer one. The worst case uses
the most expensive kind of input, because writing to OpenAI's cache can cost
more than plain input.

**Three limits that are easy to mix up** (GPT-6 Luna, OpenAI's pages on
2026-12-29):

| Limit | Tokens | Whose |
|---|---|---|
| What the model can take | 922,000 in, 128,000 out | OpenAI |
| Up to where the entered price holds | 272,000 in; above it OpenAI charges more for the whole request | the price row, `--max-input-tokens` |
| What CodeSage sends at most per call | 12,000 in, 2,000 out | `LLM_MAX_INPUT_TOKENS_PER_CALL`, `LLM_MAX_OUTPUT_TOKENS_PER_CALL` |

"One call costs at most" uses the last line. A review is several calls;
`LLM_MAX_*_TOKENS_PER_RUN` limits all of them together.

**What happened to a reservation can always be told:**

```text
reserved ----> released          never sent, costs nothing
    |
    v
dispatched --> settled           sent, cost known
    |
    +--------> settled_unknown   sent, cost unknown: charged in full
    |
    +--------> not_charged       proof that nothing ever left: costs nothing
```

`dispatched` is saved before the request leaves, and only one caller ever gets
the answer "go". After a crash a row that is still `reserved` was never sent,
and a `dispatched` one may have cost money. It can never be released.

**An error is no proof.** OpenAI does not say that a failed request is free. So
every HTTP error, timeout and lost connection is charged in full. Only two
errors prove that nothing left: the server's name could not be resolved, or
the server refused the connection. The HTTP library has to report them; the
same error from a database that is down proves nothing.

**A call that used more than was reserved**, in money or in tokens, is recorded
with its real cost, and the emergency stop goes on in the same transaction: the
worst case was wrong, so no other call is safe until a person has looked.

**Nothing stays open.** Every minute the review worker closes what nobody closed:
never sent after 10 minutes, released; sent, after 5 more minutes, charged in
full. An answer that comes later changes no amount. If it did cost more than is
on record, the emergency stop goes on.

**An answer is not forgotten when the database fails.** It stays in the memory of
the worker, which sends nothing new until the next clean-up has stored it.

**The books have to balance.** When a transaction commits, PostgreSQL compares
each budget it touched with the sum of its reservations and rolls back if
they differ. `reserved` can never grow above the limit. The limit of a running
period can be lowered by hand, never raised.

**Emergency stop.** `UPDATE app_settings SET ai_emergency_stop = true` is
enough. From its commit on, PostgreSQL itself refuses every new reservation and
every dispatch, whatever `ai_enabled` says. A request dispatched before that
may still be on its way, and can be settled.

### Rate limits (development)

Per minute and caller, counted in Redis in a sliding window
(`backend/src/app/api/rate_limits.py`):

| Requests | Limit | Counted per | Redis down |
|---|---|---|---|
| start of a sign-in / callback | 10 / 20 | address | 503 |
| reading | 240 | user | goes on |
| changing something | 30 | user | goes on |
| administration | 120 | user | goes on |
| without a session | 120 | address | goes on |
| webhooks | 3000 | address | goes on |
| `/health`, `/ready` | none | | |

- Above the limit: 429 with `Retry-After`, and the same body whatever was asked
  for. Every route needs a limit or a place on the exempt list; a test walks all
  of them.
- Withdrawing consent and signing out never depend on Redis.
- Redis holds no user id and no address, only an HMAC of them.
- Only the address of the connection counts. `X-Forwarded-For` is ignored
  everywhere, so nobody can choose their own.

**Size of a request.** More than 64 KiB is refused with 413 before it is read. The webhook
has a limit of its own (1 MiB by default, see below).

**GitHub's limits.** An answer 429, or a 403 that GitHub marks as a limit, stops all
requests of that kind in every process until the time GitHub gives, at most one hour
(`app/github/rate_limit.py`). Any other 403 is still a refusal. Reading waits up to five
seconds, writing is never repeated.

### Review quota (development)

Every GitHub account has a number of reviews per UTC day and month:
`QUOTA_REVIEWS_PER_DAY` (10) and `QUOTA_REVIEWS_PER_MONTH` (30), unless
`account_quotas` says something else for it. There is no "unlimited".

- Counting and accepting happen in one transaction, one event of an account
  after the other. Fifty events at once cannot get more than what is left.
- What counts is every accepted review, however it ended. Installing the App
  again starts nothing at zero.
- A blocked pull request gets one polite comment per UTC day at most. It is
  claimed in the database before it is posted and never tried again: rather
  none than two. Before it, consent is asked for once more.
- The comment needs the App permission "Pull requests: Read and write",
  accepted by the installation. Without it nothing is posted.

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
uv run poe review-worker   # terminal 3: works through reviews and the budget clean-up
```

#### Pull request events

No pull request is reviewed yet. The worker only decides whether an event
MAY be reviewed, and records the answer. Deciding asks nobody: no request to
GitHub, none to OpenAI, no diff. Afterwards at most one comment is posted, if
the account has no reviews left (see "Review quota").

| Event | Result of the delivery | Row in `review_runs` |
|---|---|---|
| any action but `opened`, `synchronize`, `reopened`, `ready_for_review` | `ignored_action` | none |
| the payload has the wrong shape | `invalid_payload` | none |
| the repository is unknown, or no longer in the event's installation | `skipped_no_consent` | none |
| no consent that counts for this event | `skipped_no_consent` | `skipped_no_consent` |
| consent, but the reviews switch does not count for this event | `skipped_reviews_off` | `skipped_reviews_off` |
| both count, and the account has reviews left | `queued` | `queued` |
| both count, and it has none | `quota_blocked` | `quota_blocked` |

**Which consent and which switch count for an event.** The ones that were
in effect when the event was received, if they still are when it is
processed. The `INSERT` that records a pull request delivery also records
them, in the same statement:

- `authorized_consent_id`: the consent that counted at that moment;
- `authorized_switch_on_number`: which switching on of the reviews was in
  effect. The database counts them per repository
  (`repositories.reviews_switch_on_number`).

One statement sees one committed state of the database, so no clocks are
compared, and the event and its snapshot are stored together or not at all.
A trigger refuses every later change of the snapshot, of the arrival time
and of what the delivery is about; a retry and a redelivery keep them. When
the event is processed, the same consent must still count, and the reviews
must be on with the same number. A consent that was withdrawn and given again is another one, and
off and on again is another number: neither covers what was already waiting.
An event without a snapshot is not covered. (The consent must also carry an
earlier time than the event. That is a second check, not the first.)

"Allowed" is an answer for that moment. It is not stored, and the later
review has to ask again right before it calls GitHub or OpenAI. The
question takes no lock on the repository or its consent: pull requests never
make somebody who withdraws consent wait or try again.

**What is stored** in `review_runs`: the repository, the installation it
belonged to, the delivery id, the number of the pull request, the status and
two times. No title, author, branch, commit or code. The row is written in
the transaction that marks the delivery as processed, and the delivery id is
unique: one event is one row, however often it is delivered or tried.

A repository that is transferred keeps its row in `repositories`, but its
runs stay with the former owner: only runs recorded under the repository's
present installation are ever shown. (No route shows runs yet.) An App that
is uninstalled and installed again has a new installation id, so earlier runs
are not shown to the same owner either.

Limits to know:

- "Received" is the moment CodeSage stores the delivery, not the moment
  something happened at GitHub.
- Deliveries that are waiting while migration `0010` runs have no snapshot:
  they are skipped, not reviewed. Stop the API and the worker before that
  migration: an older worker does not look at the snapshot.
- Rows of events that were skipped are deleted after 90 days. All other rows in
  `review_runs` are kept without a time limit, also after the App is uninstalled.
  Delivery records are deleted after 30 days.

#### How a review run is worked through

A queued run is taken by the review worker (`uv run poe review-worker`, a process and a
queue of its own, two runs at once at most), and ends in one of these states. A run only goes forward; a trigger refuses everything else.

| State | Meaning | `end_reason` |
|---|---|---|
| `completed` | reviewed | none |
| `not_reviewed` | nobody did anything wrong | `not_authorized`, `too_old`, `pull_request_closed`, `already_reviewed`, `too_large`, `nothing_to_review`, `ai_off` |
| `failed` | something went wrong | `github_unavailable`, `github_refused`, `kept_changing`, `timed_out`, `internal_error`, `interrupted`, `no_reviewer`, `ai_unavailable`, `ai_failed`, `not_published` |
| `superseded` | a newer push took over | none |

Permission (consent, switch, still wanted) is asked again before every request to
GitHub. Reviewed are Python files only: no vendored, generated or migration files, and
nothing whose name looks like a secret. Above `REVIEW_MAX_FILES`,
`REVIEW_MAX_CHANGED_LINES` or `REVIEW_MAX_DIFF_BYTES` nothing is reviewed.

With the AI switched off, a run ends as `ai_off` and nothing is stored: a simulated
answer is no review.

#### What a review does (development)

Tested with simulated answers only. No real model has reviewed anything yet.

1. ruff and bandit read the changed files, with fixed rules of CodeSage. The
   configuration of the repository is not used.
2. The model gets the changed parts in groups that fit into one call, without secrets,
   and may use five tools that only read: `get_diff`, `read_file`, `search_repo`,
   `run_linter`, `run_security_scan`. There is no tool to write, approve or merge.
3. Each finding has to name a file and lines of this change. Others are dropped.
4. Findings of all three are merged, and the 15 most important are stored.

A file the model has not seen completely counts as left out (`files_left_out`): no
budget for it, changes without room, or a line above 4,000 characters. The same commits
can then be reviewed again.

| Stored | Without |
|---|---|
| `findings`: place, severity, text, at most 5 lines of code | the rest of the file |
| `tool_calls`: tool, path, lines, hash of the result | what was read |

Texts and code of findings are deleted after 30 days. Place, severity and a fingerprint
stay.

**Traces (optional).** With `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` and
`LANGFUSE_SECRET_KEY` set, each model call is reported to Langfuse: run id, task, model,
effort, outcome, tokens, cost and duration. Never code, prompts, answers, paths or names.
This was tested against a stand-in, not against Langfuse itself.

#### How a review is shown on GitHub (development)

Tested with simulated answers only. Nothing was ever posted on a real pull request.

1. A check run with its result: green if everything was looked at and nothing was found,
   otherwise neutral. Never red: CodeSage does not block a merge.
2. One summary, written again after every push.
3. Comments at the lines. What was said before on this pull request is not repeated.

Text of the model is shown as plain characters: no links, images or @names. Permission is
asked between the steps. If a step fails, the run ends as `not_published`, and the
findings stay stored. A simulated result is never published.

#### Tests written by the model (development)

Off by default. With `REVIEW_GENERATE_TESTS=true` the model writes, after a finished
review, one pytest file for each changed public function, at most five. That is up to five
more paid calls, within the limits of the run. Tested with simulated answers only.

- Each answer is checked as text: only imports and names from a list, no files, no network,
  no endless loops (`app/testgen/validator.py`).
- What passes is stored, otherwise the reason. **Nothing is run, published or committed.**
  The code is deleted after 30 days.
- Whatever goes wrong here, the review stays finished.

#### The sandbox (development)

Runs generated tests, and only for a repository that is **private**, approved by an
administrator, and has a consent that counts. Both switches are off by default.

| Container | Has | Does not have |
|---|---|---|
| 1. packages | a list, and a proxy to `pypi.org` and `files.pythonhosted.org` | any code of the repository |
| 2. tests | code, tests, packages | any network |

Both: read-only, no rights, 512 MB, one processor, a time limit, removed afterwards.

```powershell
docker build --tag codesage_sandbox:local sandbox-image
docker build --tag codesage_egress_proxy:local egress-proxy
docker compose up --detach egress-proxy
Set-Location backend
uv run poe sandbox-worker      # a process of this machine, never a container
```

- A test ends as `kept`, `regression_candidate` or `discarded`. That is a hint for a
  person: the code under test could write its own report. Nothing is ever committed.
- GitHub is asked before every run whether the repository is still private. Subscribe the
  GitHub App to the event **Repository** as well: it ends the approval at once.
- On a developer machine the containers share the kernel (runc). Production needs gVisor
  and does not start without it. What the sandbox does not protect against is written in
  `backend/src/app/sandbox/__init__.py`.

Tried with real Docker on 2027-01-01 (runc): 28 of 28 tests. Not tried: gVisor, ARM64, and
a repository on GitHub.

#### Asking for a review again

`POST /api/v1/repos/{repo_id}/runs/{run_id}/rerun`, for people with write access. It is a new
run that uses the quota; consent, switches and budgets are asked again.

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
| `0006` | `repo_consents`, with the trigger that keeps every consent on record |
| `0007` | one more reason a consent can end: the App was suspended |
| `0008` | `repositories.reviews_disabled_at`; two triggers: reviews need an open consent, and an ended consent switches them off |
| `0009` | `review_runs`: pull request events that were not reviewed, and why |
| `0010` | `consent_text_activations`; `repositories.reviews_switch_on_number` and `agreements_void_until`; the snapshot on `webhook_deliveries`; four triggers that keep all of it honest |
| `0011` | `model_prices`, `budget_periods`, `budget_reservations`, `account_quotas`, `app_settings`; triggers that guard money and switches |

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
  repository that is removed, or that is added (again, or under another
  installation), loses both, and so does every repository of an installation
  that is suspended or uninstalled, also when that event arrives late.
  Reviews are switched on by an administrator of
  the repository only, and only while it has a consent (see "Consent to AI
  reviews").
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

It plays one made-up installation through twelve steps (install, duplicate,
add, remove, late events, two pull requests that are skipped because there
is no consent, suspend, unsuspend, permissions, uninstall), looks into the
database after each and deletes its records at the end: the installation, its
repositories, the runs recorded for them and the delivery records of its
events.
The ids it uses have nineteen digits, far above anything GitHub hands out,
and the cleanup deletes only rows that match them and the account name
`codesage-synthetic`.

Not handled yet: `repository` events (rename, visibility change, deletion),
so a stored name or `private` flag can be out of date; and installations
whose `created` payload is larger than the body limit (it is refused with
413).

### Tests, coverage and the test services

No test reaches another machine: `tests/support/network_guard.py` refuses every
connection that does not stay here, and fails the test.

Tests that need PostgreSQL or Redis use throwaway services of their own,
defined in `backend/docker-compose.test.yml`: the containers
`codesage_postgres_test` on 127.0.0.1:55433 and `codesage_redis_test` on
127.0.0.1:56380. They are a separate Compose project (`codesage_test`), keep
their data in memory only, mount no volume and read no `.env`. Their
credentials are labelled dummy values. The test fixtures refuse every other
database and every other Redis, including the development ones on 55432 and
56379.

Two more things keep a test away from the development services. The settings a
test gets from `make_settings()` point at the two test services unless it names
another target. And a guard (`backend/tests/support/connection_guard.py`),
active for the whole run, checks every PostgreSQL and Redis connection the test
process opens: any other target is refused before a socket is opened, and the
test fails even if the application swallowed the error. The guard covers the
test process only, not a subprocess a test might start.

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
| `backend-tests` | All tests, in four parts side by side, each with its own test database. |
| `backend` | ruff, mypy, the coverage gate over all four parts. Fails if one of them failed. |
| `frontend` | ESLint, Vitest, type check and production build. |
| `arm64-build` | The backend image builds and imports on `linux/arm64`, the production CPU. |
