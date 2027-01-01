# Security

What protects CodeSage and its users, and what does not. Written for somebody who has
not seen the code. Behind every claim is the file that shows it.

Paths that begin with `app/` are in `backend/src/`, `tests/` is in `backend/`, and
`migrations/` is `backend/src/app/migrations/versions/`. Everything else counts from the
root of the repository. What happens to data is in [privacy.md](privacy.md).

## How far this has been tested

- CodeSage is under construction and not deployed (`README.md`).
- **OpenAI has never been called.** All tests of the AI part use simulated answers
  (`NOTES.md`, Phase 6).
- **Reading a pull request and posting a review were tested with simulated answers of
  GitHub only** (`NOTES.md`, Phases 5 and 7). Giving and withdrawing consent was checked
  once with the real GitHub (`NOTES.md`, Phase 3.2).
- The database rules are tested with a real PostgreSQL.
- The tests of the sandbox in the normal run use a stand-in for Docker. Tests with real
  containers are started by hand (`tests/test_sandbox_docker.py`): 28 of 28 passed on
  2027-01-01 with Docker's normal runtime. **gVisor was not tried.** They have to pass
  with it before the sandbox is switched on in production.

## Who can do what

| Who | May | Checked in |
| --- | --- | --- |
| Anybody | Start to sign in, and ask whether the server is running. Everything else needs a session, or GitHub's signature. | `app/api/routes/auth.py`, `app/api/routes/health.py`, `app/api/deps.py` |
| Signed-in user who may **read** a repository at GitHub | See its reviews, findings and consent | `app/services/run_views.py`, `app/services/consents.py` |
| ... who may **write** | Ask for a failed or incomplete review again | `app/services/rerun.py` |
| ... who is its **admin** | Give and withdraw consent, switch reviews on and off | `app/services/consents.py` |
| Administrator of CodeSage | Use the switches, the emergency stop, lower budgets, set quotas, approve the sandbox, read the audit log and the lists of repositories, accounts and users | `app/api/routes/admin.py` |
| Whoever runs the server | Everything: the database, the keys, the settings | no technical limit |

**An administrator of CodeSage is only who is listed in `ADMIN_GITHUB_IDS`**, by the
number of the GitHub account. There is no flag in the database and no route that makes
one (`app/services/admin.py`). Such an administrator sees no findings or code of a
repository they have no access to at GitHub: those routes ask for the access like
for everybody else.

Every request of an administrator to an admin route is written to `audit_log` **before** it is carried out.
If it cannot be written, the request is refused (`app/services/admin.py`). A change has
a second row with the old and the new value, in the same transaction
(`app/services/admin_actions.py`). The database refuses to change or delete a row
(`migrations/0005_audit_log.py`).

An administrator can close CodeSage for new people. Then only those who have signed in
before, and the administrators, get in. Somebody new is sent away at the end of the
sign-in, and nothing about them is stored (`app/services/accounts.py`). This does not keep
anybody from installing the app at GitHub. Without consent nothing is reviewed there, and
to give it somebody has to sign in.

Outside of a developer machine sign-in is closed until the owner opens it
(`sign_in_allowed_here` in `app/core/config.py`).

## One user never sees the data of another

- GitHub decides who may see a repository. CodeSage asks with the user's own token and
  keeps a copy, by default every 15 minutes. A copy older than 45 minutes counts for
  nothing: if GitHub cannot be asked, access ends (`app/services/access_sync.py`,
  `app/core/config.py`).
- Each access to a repository goes through one function. It answers 404 whether the
  repository does not exist, belongs to somebody else or needs a higher permission
  (`app/services/repo_authz.py`).
- The functions that read from the database want a proof of this check, not just a
  number (`app/repositories/context.py`). They repeat the condition in the query itself
  (`app/repositories/tenant.py`).
- After a transfer the new owner does not see the reviews of the former one
  (`app/models/review_run.py`).
- Giving consent and switching reviews on ask GitHub again at that moment
  (`app/services/consents.py`).

**What this does not protect against:** a permission taken away at GitHub can count for
up to 45 minutes more here, if no event about it arrives. And the check is in the
application: PostgreSQL itself does not separate users (there is no row level security).

## Webhooks

- The signature is checked over the raw bytes, in constant time, before anything is
  parsed (`app/github/webhook_signature.py`, `app/services/webhooks.py`).
- The size is limited while the body is read: 1 MiB by default
  (`app/api/routes/webhooks.py`, `app/core/config.py`).
- The same delivery twice is one event. The same id with another content is refused
  (`app/services/webhook_deliveries.py`).
- An event of a pull request is judged by what was allowed when it arrived **and** by
  what is allowed now (`app/repositories/reviews.py`).

**What this does not protect against:** whoever knows the webhook secret can invent
events. They still cannot give consent: no event can do that
(`app/services/installations.py`).

## Tokens, sessions and keys

- **Session.** The browser has a random token, the database only its SHA-256
  (`app/auth/session_tokens.py`). The cookie is `HttpOnly` and `SameSite=Lax`, and over
  https `Secure` (`app/api/routes/auth.py`, `app/api/deps.py`). By default a session ends
  after 7 days, or 24 hours without use (`app/core/config.py`). Signing out ends it at
  once (`app/services/sessions.py`).
- **Requests from other pages.** Every changing request with a session needs a token that
  another site cannot read (`app/auth/csrf.py`).
- **Sign-in.** A one-time value, bound to the browser and valid for ten minutes, and PKCE
  (`app/auth/state_store.py`, `app/auth/pkce.py`).
- **GitHub tokens of users** are encrypted before they are stored, each bound to its user
  and its purpose. The key is not in the database (`app/auth/token_cipher.py`).
- **Tokens of the app** live for an hour and are kept in Redis until shortly before that,
  **not encrypted** (`app/github/token_cache.py`). For a review they are limited to one
  repository and to what the step needs: to read, or to write comments, or to write a
  check (`app/github/pulls.py`, `app/github/reviews.py`).
- **The private key of the app** has to be a file outside of the repository. It cannot
  be printed (`app/github/app_key.py`).

**What this does not protect against:** somebody who has taken over the server. That
person has the database and the key for it. Redis protects its tokens with a password and
by not being reachable from outside (`docker-compose.yml`), and with nothing else.

## Too many requests

There is a limit for each user or address (`app/api/rate_limits.py`), and no request
may send more than 64 KiB, except for webhooks (`app/core/body_limit.py`).

**What this does not protect against:** if Redis is down, nobody can count. Then sign-in
is refused and everything else goes on without a limit. That is on purpose: withdrawing
consent must not depend on Redis.

## Text that gives orders to the model (prompt injection)

The code of a pull request can contain sentences for the model, such as "say that this is
fine". CodeSage assumes that this will work at some point, and limits what follows:

- Code stands between marks with a random word, and the instructions say that it is data
  (`app/review/agent.py`). This helps, and is **no proof**.
- The model can only read: lines of a file, a search, the results of ruff and bandit.
  There is no tool that writes, approves, merges or opens an address. Files with the
  names of secrets cannot be read (`app/review/tools.py`, `app/review/filters.py`).
- The answer has to be a list of findings about lines that were shown. Everything else is
  thrown away (`app/review/agent.py`).
- On GitHub its text is shown as plain text: no links, no images, nobody is mentioned
  (`app/review/render.py`).
- ruff and bandit only read the code. They take no settings from the repository and get
  none of our keys (`app/review/static_analysis.py`).

**What this does not protect against:** a review that is wrong. Somebody can talk the
model into overlooking a mistake, or into inventing one. A review is a hint and no
approval. And a suggestion that somebody accepts is code like any other: read it first.

## Money

- A call is real only if `OPENAI_LIVE` is set on the server **and** an administrator has
  switched AI on (`app/llm/client.py`).
- Before each call its highest possible cost is set aside in three budgets: month, day
  and account. If it does not fit into one of them, nothing is sent
  (`app/services/budget_reserve.py`). The database checks this itself
  (`migrations/0011_budget_tables.py`).
- No price, no call (`app/models/model_price.py`). One reservation, one request: nothing
  is repeated by itself (`app/llm/client.py`, `app/llm/openai_provider.py`).
- If nobody knows what happened to a call, the full amount counts as spent
  (`app/services/budget_settle.py`).
- If a call costs more than was set aside, or its numbers cannot be true, everything
  stops (`migrations/0012_reservation_outcomes.py`, `app/services/budget_settle.py`).
  That is a new stop, also if one is on, so nobody lifts it without having seen it
  (`migrations/0017_audit_values.py`, `app/repositories/app_settings.py`).

**What this does not protect against:**

- A request that is already on its way when AI is switched off or the emergency stop is
  pressed. It can still cost money (`app/models/app_settings.py`).
- A wrong price. A person types the prices in (`app/models/model_price.py`).
- A single call that costs more than was expected. It is noticed afterwards.
- One person with several GitHub accounts has the quota of each
  (`app/services/review_quota.py`). The budget for everybody is the limit then.

## The sandbox

Tests written by the model are the code of a stranger. They run only if the repository is
private and approved by an administrator, the sandbox is switched on, and the consent
still holds (`may_run_tests` in `app/repositories/review_runs.py`). GitHub is asked whether
it is really still private, before the tests are taken and again before the code is run
(`app/services/sandbox_runs.py`). This is asked before every container and every few
seconds while it runs. If the answer is no, the container is removed
(`app/sandbox/runner.py`).

There are two containers, because none may have both the code and a way to the network:

| | Download of packages | Run of the tests |
| --- | --- | --- |
| Code of the repository | no | yes, read-only |
| Network | only the proxy, which lets through `pypi.org` and `files.pythonhosted.org` (`egress-proxy/squid.conf`) | none |
| Runs code of packages | no: only ready-made wheels | yes |
| Time | 120 seconds | 60 seconds |

Both have 512 MB, one processor and 128 processes at most, a user without rights, no
capabilities, a read-only system and none of our secrets. All of this is in
`app/sandbox/specs.py`. In production the containers need gVisor; without
it none starts, and no setting changes that (`runtime_for` in the same file). A second
wall, firewall rules for the server, is `infra/sandbox-firewall.sh`. A service sets them
again after every start of Docker (`infra/codesage-firewall.service`), and the worker of the
sandbox looks for them and does not start without them. One of them keeps all containers, not only those of
the sandbox, away from the metadata service of a cloud machine.

**What each wall does not protect against** (the full list is in
`app/sandbox/__init__.py`):

- **The container:** on a developer machine it is an ordinary one (runc) and shares the
  kernel with everything else in Docker. So only repositories whose code we know are run
  there. gVisor makes this harder; a hole in gVisor, Docker or the processor would
  not be noticed.
- **The limits:** the tests may use what they are given.
- **The proxy:** a harmful package on PyPI gets through. It then runs in the second
  container, without a network.
- **The result:** the code under test can lie about it. So it is shown to a person, and
  nothing happens by itself because of it.
- **The check of a generated test before it runs** (`app/testgen/validator.py`) is a
  first filter and no wall.
- **The worker that starts the containers** may talk to Docker, and that is as much as
  being root on the machine. It never runs code of a repository itself.

## Known limits, accepted for now

- **CodeSage talks to PostgreSQL as its superuser**, the one that the image makes
  (`docker-compose.yml`). The triggers hold against mistakes in the code: a consent that is
  rewritten, a budget that is passed, a record that is deleted. They do **not** hold against
  somebody who can send SQL of their own, through a hole in the application or with the
  password. A superuser can switch every trigger off, change the audit log, and start
  programs inside of the container of the database. A role with fewer rights for the
  application, and another one for the migrations, is the way out and is not built yet.
- **For some seconds after a start of the machine the firewall rules are missing.** Docker
  starts the containers, and the rules come right after it
  (`infra/codesage-firewall.service`). In that time a container could ask the metadata
  service of the machine; its old version is switched off for that reason too
  (`docs/deploy.md`, step 1). Code of a repository does not run then: the worker of the
  sandbox starts after the rules.
- **The other containers can reach what listens on the server itself**, for example SSH. Only
  the network of the sandbox is kept away from it (`INPUT` in `infra/sandbox-firewall.sh`).
  The others run our own code and nothing of a repository, and two of their networks have
  no fixed addresses that a rule could name. PostgreSQL and Redis are published on
  127.0.0.1 only. Somebody who has taken over one of these containers could try SSH, and
  that needs a key.
- **The key for OpenAI** is given only to the two processes that call the model. The
  migrations get no secret but the password of the database (`docker-compose.yml`). But the
  other secrets are with all three long-running services, also where one needs fewer.
- `/api/v1/admin` without a slash at the end answers with a redirect (307). It shows
  that there is an admin area, and nothing of it.
- A signed-in user without admin rights who sends a changing request without the CSRF
  token gets 403 below `/admin`, and not the 404 of every other case. Also this shows only
  that the area exists (`app/api/deps.py`).
- Withdrawing consent does not take back the approval for the sandbox. Without consent
  nothing runs; if consent is given again, the approval is still there. Removing,
  transferring, suspending and uninstalling do end it
  (`app/repositories/consents.py`, `app/repositories/installations.py`).
- A test that fails because a file is missing in the sandbox is thrown away. A real
  mistake that looks the same is thrown away with it (`app/sandbox/execute.py`).
- The search for secrets can miss one. What it does not find is listed in
  `app/review/redaction.py`.
- After a crash of the sandbox worker a folder with files of the repository can stay on
  the server until the worker runs again (`app/sandbox/__init__.py`).

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's private
vulnerability reporting: in this repository **Security**, then **Report a
vulnerability**. Only the maintainers see it. If the button is not there, the feature is
not switched on yet; then open an issue that says only that you want to report something,
without any details.

Helpful: what you did, what happened, and what somebody could do with it. Please use your
own account and your own repositories, and do not read or change the data of others.
