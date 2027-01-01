# CodeSage — build notes

Append-only learning log. One entry per step (template in CLAUDE.md), one
recap per phase. Newest entries at the bottom.

## Progress

- [x] Phase 0.1 — Pre-flight + monorepo skeleton (2026-12-23)
  - [x] Pre-flight checks recorded
  - [x] Skeleton plan approved
  - [x] Skeleton built, lint + tests green
  - [x] Manually verified
- [x] Phase 0.2 — docker-compose.yml (project `codesage`) (2026-12-23)
- [x] Phase 0.3 — Core: settings, logging, error handlers, /health, /ready (2026-12-23)
- [x] Phase 0.4 — pre-commit, pytest + coverage, test DB fixture, CI skeleton (2026-12-23)
- [x] Phase 0 recap written (2026-12-23)
- [x] Phase 1.1 — GitHub App JWT -> installation token, Redis cache (2026-12-23)
- [x] Phase 1.2 — POST /webhooks/github: HMAC, delivery dedupe, 202, enqueue (2026-12-23)
- [x] Phase 1.3 — Models + first migration (installations, repositories); installation and repository webhook handlers (2026-12-23)
- [x] Phase 1.4 — webhook_deliveries model + migration; durable delivery tracking (2026-12-23)
- [x] Phase 1 recap written (2026-12-23)
- [x] Phase 2.1 — Sign in with GitHub: /auth/github/login + callback, one-time state in Redis (2026-12-23)
- [x] Phase 2.2 — users, user_credentials (Fernet), sessions (hashed), /me, /auth/logout, CSRF token (2026-12-24)
- [x] Phase 2.3 — Access sync -> repo_access, token refresh, revocation (2026-12-24)
- [x] Phase 2.4 — require_repo_access, scoped repository layer, admin dependency (2026-12-25)
- [x] Phase 2.5 — Isolation test suite (2026-12-27)
- [x] Phase 2 recap written (2026-12-27)
- [x] Phase 3.1 — repo_consents table, consent_text_version setting, consent text (2026-12-27)
- [x] Phase 3.2 — GET/POST/DELETE /repos/{id}/consent, live GitHub admin check, audited outage withdrawal (2026-12-27)
- [x] Phase 3.3 — reviews switch, one consent gate, immediate disabling; test connection safeguards (2026-12-28)
- [x] Phase 3.4 — pull request events: skipped_no_consent, consent at receipt and processing, review_runs (2026-12-28)
- [x] Phase 3 recap written (2026-12-28)

## 2026-12-23 - Phase 0.1: pre-flight record (read-only)

Everything below was collected with read-only commands. Nothing was started,
stopped, created or removed. This is the "before CodeSage" snapshot. The rule
that follows from it: CodeSage only ever touches Docker objects whose name
starts with `codesage_`.

Details of unrelated projects and services on the development machine are
deliberately left out of this public file. The commands at the end reproduce
the full picture locally.

### CodeSage ports

| Port  | Purpose    | Listener | In a Windows excluded range | Result |
|-------|------------|----------|-----------------------------|--------|
| 55432 | PostgreSQL | none     | no                          | free   |
| 56379 | Redis      | none     | no                          | free   |
| 8100  | API        | none     | no                          | free   |
| 5174  | Frontend   | none     | no                          | free   |

All four are free, so Phase 0.1 may continue.

Watch-out: 55432 and 56379 sit inside the Windows dynamic (ephemeral) port
range 49152-65535. Windows and Hyper-V hand out ports from that range and can
reserve whole blocks of it at boot. They are free now, but a future reboot
could reserve them, and Docker would then fail with "ports are not
available". Re-run the port check if that ever happens.

### Existing Docker state (not ours)

- Engine: Docker Desktop, linux/amd64, about 8 GB memory for the whole Docker
  VM. Default runtime runc. No runsc (gVisor), which is expected: gVisor is
  production-only.
- DocuMind: Compose project `documind` with 7 containers, 4 volumes
  (`documind_*`) and 1 network (`documind_default`). Its host ports are 5173,
  5433, 6379, 8000, 8001 and 8081, all bound to 127.0.0.1.
- Other, unrelated containers, volumes and networks exist as well.
- Nothing named `codesage` or `codesage_*` exists yet.

### Local services and listening ports (not ours)

- A native PostgreSQL Windows service listens on 5432.
- No Redis service or process.
- Ports already taken by local services or claimed by stopped containers:
  5173, 5432, 5433, 6379, 8000, 8001, 8080, 8081.

None of these collide with 55432, 56379, 8100 or 5174.

### Toolchain

| Tool   | Version | Note |
|--------|---------|------|
| git    | 2.53.0  | |
| uv     | 0.13.14 | |
| Python | 3.14 is the default `python` | 3.11.9 is installed and visible to uv; the backend must pin 3.11 |
| Node   | 24.14.1 | |
| npm    | 11.11.0 | |
| Docker | 29.6.1  | Docker Desktop, amd64; production is ARM64 |

### Observations

- Local dev is amd64 and production is ARM64, so every image in Phase 0.2
  must be multi-arch.
- The Docker VM memory is shared with DocuMind, so CodeSage's Compose memory
  limits in Phase 0.2 must be small.

### Commands used (PowerShell, all read-only)

```powershell
docker ps -a --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"
docker compose ls -a
docker volume ls
docker network ls
docker info --format "default={{.DefaultRuntime}} cpus={{.NCPU}} mem={{.MemTotal}}"
Get-NetTCPConnection -State Listen | Sort-Object LocalPort -Unique
Get-NetTCPConnection -LocalPort 55432,56379,8100,5174 -State Listen -ErrorAction SilentlyContinue
netsh interface ipv4 show excludedportrange protocol=tcp
netsh interface ipv4 show dynamicport tcp
Get-Service | Where-Object { $_.Name -match 'postgres|redis|memurai' }
uv python list --only-installed
```

## 2026-12-23 - Phase 0.1: monorepo skeleton

### Built

An empty but fully tooled monorepo. There is no feature yet; what exists is
the machinery that every later step relies on:

- A Python 3.11 backend package `app` with the six layer packages, a linter,
  a formatter, a strict type checker, a test runner and a task runner.
- A React 18 + Vite + TypeScript frontend that renders one page on port 5174,
  with a linter, a type check, a test runner and a production build.
- Placeholders for the sandbox image, the egress proxy, evals and docs.
- `.env.example`, a README stub and a wider `.gitignore`.

Result of the checks: ruff clean, mypy --strict clean (8 files), 7 backend
tests pass, ESLint clean, 1 frontend test passes, production build succeeds.

### Files

| File | Purpose |
|------|---------|
| `backend/pyproject.toml` | Project metadata, Python pin, dev tools, config for ruff, mypy, pytest and the poe tasks. The one config file of the backend. |
| `backend/.python-version` | `3.11`. uv reads it and picks that interpreter. |
| `backend/uv.lock` | Exact version and hash of every installed package. Generated, committed. |
| `backend/src/app/__init__.py` | Package root. Exposes `__version__`, read from package metadata. |
| `backend/src/app/py.typed` | Empty marker file: tells type checkers that this package ships type hints. |
| `backend/src/app/{api,services,repositories,models,llm,core}/__init__.py` | One package per layer. Each holds only a docstring stating that layer's rule. |
| `backend/tests/test_smoke.py` | 7 tests: the version is valid and every layer package imports and is documented. |
| `frontend/package.json` | Dependencies and the npm scripts `dev`, `typecheck`, `build`, `lint`, `test`. |
| `frontend/package-lock.json` | Exact version and hash of every npm package. Generated, committed. |
| `frontend/vite.config.ts` | Dev server on 127.0.0.1:5174 with `strictPort`, plus the Vitest settings. |
| `frontend/tsconfig.json` | Strict TypeScript rules for `src/` (browser code). |
| `frontend/tsconfig.node.json` | TypeScript rules for `vite.config.ts` (runs in Node, not in the browser). |
| `frontend/eslint.config.js` | ESLint flat config: JavaScript, TypeScript and React Hooks rules. |
| `frontend/index.html` | The single HTML page. Vite injects the bundle into it. |
| `frontend/src/main.tsx` | Entry point: mounts `<App />` into `#root`. |
| `frontend/src/App.tsx` | The only component: a heading and one line of text. |
| `frontend/src/index.css` | Three colour tokens from CLAUDE.md as CSS variables. |
| `frontend/src/App.test.tsx` | Renders `<App />` in jsdom and checks the heading. |
| `frontend/src/test/setup.ts` | Clears the rendered DOM after every test. |
| `frontend/src/vite-env.d.ts` | Loads Vite's types so `import './index.css'` type-checks. |
| `.env.example` | Variable names and safe defaults. No secrets. |
| `.gitignore` | Adds tool caches, coverage output, build output, `id_rsa*`. |
| `README.md` | Stub: what CodeSage is, principles, layout, local commands. |
| `sandbox-image/`, `egress-proxy/`, `evals/`, `docs/` | A README each that says what will live there and in which phase. |

### How it works

Backend, from `uv sync` to a passing test:

1. `uv sync` reads `pyproject.toml` and `.python-version`, finds Python 3.11,
   creates `backend/.venv` and installs exactly what `uv.lock` lists.
2. The project itself is installed too, in *editable* mode: the `uv_build`
   backend registers `src/app` so that `import app` works from anywhere,
   and edits to the source are picked up without reinstalling.
3. `uv run poe lint` runs three tools in order and stops at the first
   failure: `ruff check .` (lint rules), `ruff format --check .` (is the code
   formatted?), `mypy` (do the type hints hold, in strict mode?).
4. `uv run poe test` runs pytest, which collects `tests/test_smoke.py`.

Frontend, from `npm.cmd run dev` to a page:

1. Vite starts a dev server on 127.0.0.1:5174 and serves `index.html`.
2. The browser requests `/src/main.tsx`. Vite compiles that one file from
   TypeScript/JSX to JavaScript on demand and returns it. Nothing is bundled
   in development, which is why startup is instant.
3. `main.tsx` mounts `<App />` into the `#root` element.
4. `npm.cmd run build` first type-checks both tsconfig projects with `tsc`,
   then lets Vite bundle and minify everything into `frontend/dist/`.

### Key concepts

- **Monorepo**: backend and frontend in one repository, so one pull request
  can change an API and the screen that uses it together.
- **src layout**: the package lives in `backend/src/app`, not in
  `backend/app`. Tests can then only import the *installed* package, exactly
  as production does. With a flat layout, Python would silently import from
  the current folder and hide packaging mistakes.
- **Lockfile** (`uv.lock`, `package-lock.json`): `pyproject.toml` says
  "ruff 0.17.8 or newer"; the lockfile says exactly which version and file
  hash was installed. Everyone, including CI, gets identical packages.
- **Build backend** (`uv_build`): the tool that turns source code into an
  installable package. It is what makes `import app` work.
- **Dependency group** (`[dependency-groups] dev`): tools needed to develop
  (ruff, mypy, pytest, poe) but not to run the app. They will not be in the
  production image.
- **mypy --strict**: every function must have type hints and no value may be
  an implicit `Any`. Type errors are found before the code runs.
- **Task runner** (poe): named shortcuts defined in `pyproject.toml`. It
  replaces a Makefile, which does not work in PowerShell.
- **`strictPort`**: by default Vite quietly moves to the next port when its
  port is taken. With `strictPort: true` it stops with an error instead, so
  CodeSage can never drift onto a port another project owns.
- **jsdom**: a simulation of the browser's DOM inside Node, so component
  tests run without opening a browser.
- **Two tsconfig files**: `src/` runs in a browser (has `document`),
  `vite.config.ts` runs in Node (has no `document`). Separate configs stop
  one environment's globals from leaking into the other.

### Decisions

- **Dependencies arrive with the step that first uses them.** Phase 0.1
  installs only developer tools. *Rejected alternative:* install the whole
  stack now (FastAPI, SQLAlchemy, OpenAI SDK, Tailwind, ...). It saves a few
  commands later, but leaves a lockfile full of packages no code uses, and
  nothing to explain them with.
- **Import name `app`, distribution name `codesage-backend`.** CLAUDE.md
  refers to `app/llm/`, so the import name is fixed; the distribution name is
  what appears in package metadata.
- **`__version__` is read from package metadata**, not typed a second time,
  so it cannot disagree with `pyproject.toml`.
- **Layer packages exist from day one**, each with its rule in a docstring,
  and a test fails if one is renamed or loses its docstring.
- **`package.json` written by hand**, not generated with `npm create vite`:
  the current template installs React 19 and the project rule is React 18.
- **TypeScript pinned to 6.0.x.** TypeScript 7 exists, but the ESLint
  TypeScript plugin supports only versions below 6.1.
- **jsdom 29.x, not the newest.** jsdom 30 and later need Node 24.15; the
  installed Node is 24.14.1 and system software is not changed for this.
- **Ruff rule set `S` (bandit rules) is on for CodeSage's own code**, with
  `assert` allowed in tests only.
- **pytest-cov is deferred to Phase 0.4**, which owns coverage.
- **Approved additions to the stack:** `uv_build` (build backend), `jsdom`
  and `@testing-library/react` (with its required peer
  `@testing-library/dom`).

### Commands (PowerShell)

```powershell
# Backend (inside backend/)
Set-Location backend
uv sync
uv run poe lint
uv run poe test
uv run poe fmt
uv run python -c "import sys, app; print(sys.version_info[:2], app.__version__)"

# Frontend (inside frontend/)
Set-Location ../frontend
npm.cmd install
npm.cmd run lint
npm.cmd test
npm.cmd run build
npm.cmd run dev        # http://127.0.0.1:5174, Ctrl+C to stop
```

### Interview Q&A

**Q: Why a `src` layout instead of putting the package at the top level?**
A: With a top-level package, Python imports it straight from the working
directory, so tests pass even if the package would not install correctly.
With `src/`, the only way to import `app` is through the installed package,
so the tests exercise the same thing production runs.

**Q: What is the difference between `pyproject.toml` and `uv.lock`?**
A: `pyproject.toml` is what I ask for: names and allowed version ranges.
`uv.lock` is what I got: the exact version and hash of every package,
including indirect ones. I edit the first by hand; uv writes the second. The
lockfile is committed so that every machine and CI install the same thing,
and a changed hash is detected.

**Q: Why run mypy in strict mode on a new project?**
A: Strictness is cheap at zero lines and expensive to add later. It forces
type hints on every function and forbids implicit `Any`, so whole classes of
bugs (passing `None`, wrong argument order, a missing `await`) are caught
before the code runs. In CodeSage that matters most where money and
permissions are handled: budgets, consent and tenant checks.

### Gotchas

- `python` on this machine is 3.14. Always go through `uv run`, which uses
  the 3.11 virtual environment. Never call `pip` or `python` directly.
- In PowerShell use `npm.cmd` and `npx.cmd`. Plain `npm` resolves to a
  PowerShell script that the execution policy can block.
- The `build` script in `package.json` uses `&&`. That is fine: npm runs its
  scripts through cmd.exe, not PowerShell. In commands typed into PowerShell,
  chain with `;`.
- pytest exits with an error when it collects zero tests, so the skeleton
  needs at least one real test.
- `uv sync` warns "Failed to hardlink files" when its cache and the project
  are on different drives. It copies the files instead. Harmless.
- `types: []` in the tsconfig files means no global type packages are loaded
  automatically. Vite's types come in through `src/vite-env.d.ts`.
- A stopped container still owns its port mapping. Check `docker ps -a`, not
  only `docker ps`, before choosing a port.

## 2026-12-23 - Phase 0.2: Docker Compose stack

### Built

One `docker-compose.yml` that describes all of CodeSage's containers:

- **Always on:** PostgreSQL 16 (`codesage_postgres`, 127.0.0.1:55432) and
  Redis 7 (`codesage_redis`, 127.0.0.1:56379), each with a password, a
  healthcheck, a memory and CPU limit, capped logs and its own data volume.
- **`prod` profile (skeleton):** api, worker, sandbox-worker, egress-proxy and
  caddy. Their names, networks and limits are final. Their images, commands
  and environment arrive in Phase 9 and Phase 13, so they cannot start yet.
- **75 guard tests** that read the YAML and fail the build when one of the
  isolation, limit, network or secret rules is broken.

Manually verified: both containers healthy, correct credentials accepted,
wrong credentials rejected, `.env` ignored by git, other projects' containers
and images unchanged.

### Files

| File | Purpose |
|------|---------|
| `docker-compose.yml` | The whole stack: 7 services, 4 volumes, 4 networks, project name `codesage`. |
| `backend/tests/test_compose_file.py` | Guard tests. Parse the YAML with PyYAML; no Docker involved. |
| `backend/pyproject.toml` | Dev dependencies `pyyaml` and `types-pyyaml`; poe tasks `up`, `down`, `ps`. |
| `.env.example` | Adds `POSTGRES_USER`, `POSTGRES_DB`, empty `POSTGRES_PASSWORD` and `REDIS_PASSWORD` with rules, and `CODESAGE_RESTART_POLICY`. |
| `README.md` | "Local infrastructure" section. |

### How it works

What `uv run poe up` does:

1. poe changes into the repository root and runs
   `docker compose up --detach --wait`.
2. Compose reads `docker-compose.yml` and replaces every `${VAR}` with the
   value from `.env` (this is *interpolation*). A `${VAR:?message}` whose
   variable is empty stops everything right here.
3. Only services without a `profiles:` entry are selected: postgres and
   redis. Compose creates what they need and nothing else: the network
   `codesage_backend` and the volumes `codesage_postgres_data` and
   `codesage_redis_data`.
4. Each container runs a tiny shell script first. It refuses to continue if
   the password is shorter than 32 characters, then uses `exec` to replace
   itself with the real server.
5. Docker runs each healthcheck every 5 seconds. `--wait` returns when both
   report `healthy`.

How the passwords travel:

- `.env` -> Compose -> container **environment variable**. Never a command
  line argument.
- PostgreSQL reads `POSTGRES_PASSWORD` itself, once, when it creates the
  database in an empty volume.
- Redis has no password variable, so the start script writes the config
  (`requirepass ...`) to `redis-server -`, which reads config from standard
  input. `docker ps`, `docker inspect` and the process list show only
  `redis-server`.
- The Redis healthcheck runs `redis-cli ping`; redis-cli picks the password
  up from the variable `REDISCLI_AUTH`. The check passes only if the answer
  is `PONG`, so a wrong password means "unhealthy".
- The PostgreSQL healthcheck uses `pg_isready`, which only asks whether the
  server accepts TCP connections. It needs no password at all.

The network layout:

| Network | Members | Why |
|---------|---------|-----|
| `codesage_backend` | api, worker, sandbox-worker, postgres, redis | The application and its data stores. |
| `codesage_edge` | caddy, api | The internet-facing container can reach the API and nothing else. |
| `codesage_sandbox_egress` | egress-proxy (+ install containers at runtime) | `internal: true`: no route to the outside. |
| `codesage_egress_out` | egress-proxy | The proxy's own way out to PyPI. |

### Key concepts

- **Compose project name**: the namespace of a stack. Compose only ever
  manages containers labelled with its own project, so `docker compose down`
  here cannot touch another project's containers.
- **Profile**: a label on a service. Services with a profile start only when
  that profile is requested (`--profile prod`). One file serves development
  and production without duplicating the shared services.
- **Interpolation and the `$$` escape**: Compose expands `$VAR` when it reads
  the file. `$$VAR` means "leave a literal `$VAR`", which the shell inside the
  container expands later. That difference decides whether a secret ends up
  in the container's visible command line or not.
- **Healthcheck**: a command Docker runs inside the container on a schedule.
  "Running" only means the process exists; "healthy" means it answered.
- **`depends_on` with `condition: service_healthy`**: wait for the dependency
  to be healthy, not merely started.
- **Named volume**: storage managed by Docker that outlives the container.
  Removing the container keeps the data; only `down -v` deletes it.
- **Publishing on 127.0.0.1**: `"127.0.0.1:55432:5432"` makes the port
  reachable from this machine only. Without the address, Docker publishes on
  every network interface.
- **Internal network**: a Docker network with no gateway to the outside.
  Containers on it can talk to each other and nowhere else.
- **Resource limits**: `deploy.resources.limits` becomes a cgroup limit. A
  container that exceeds its memory limit is killed; it cannot take memory
  from other projects.
- **`no-new-privileges`**: a process inside the container can never gain more
  privileges than it started with (setuid binaries stop working).
- **YAML anchor** (`&name` / `*name`): define a block once, reuse it. Used
  for the log settings.
- **`exec` in a start script**: replaces the shell with the server process,
  which becomes process 1 and receives Docker's stop signal directly.

### Decisions

- **One Compose file with a `prod` profile.** *Rejected alternative:* a
  separate `docker-compose.prod.yml`. PostgreSQL and Redis would be defined
  twice and drift apart, and the guard tests would have to merge two files.
- **Exact image versions** (`postgres:16.16-alpine`, `redis:7.4.12-alpine`,
  `caddy:2.11.9-alpine`), all published for amd64 and arm64. DocuMind uses
  the floating tags `postgres:16-alpine` and `redis:7-alpine`; pulling those
  for CodeSage would move the tag DocuMind's containers are created from.
- **Explicit `name:` on every volume and network**, so the real names never
  depend on the project name or a `-p` flag.
- **Passwords: required, at least 32 characters, never in a command line.**
  Compose rejects an empty value; the container rejects a short one.
- **Redis `maxmemory 96mb` with `noeviction`** under a 128 MB limit: Redis
  refuses new writes before the kernel kills it, and never silently drops a
  queued job.
- **`restart: no` in development**, so the containers do not start with
  Docker Desktop and take memory unasked. Production sets `unless-stopped`.
- **The proxy is not on `codesage_backend` and Caddy is only on
  `codesage_edge`**: neither the sandbox side nor the public side has a
  network path to the database.
- **How the sandbox worker gets Docker access is left open** on purpose. It
  is a security decision for Phase 9; a guard test fails if someone mounts
  the Docker socket before then.
- **No poe task deletes volumes.**

### Commands (PowerShell)

```powershell
# Once: create .env, then set the two passwords in it by hand
Copy-Item .env.example .env
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { $_.ToString('x2') })

# Validate the file without printing anything
docker compose config --quiet; $LASTEXITCODE

# Daily use (inside backend/)
uv run poe up
uv run poe ps
uv run poe down

# Inspect limits and health
docker inspect codesage_postgres codesage_redis --format "{{.Name}} mem={{.HostConfig.Memory}} cpu={{.HostConfig.NanoCpus}}"
docker inspect codesage_redis --format "{{.State.Health.Status}}"

# Authentication check without showing a password
docker exec codesage_redis redis-cli ping
docker exec -e REDISCLI_AUTH=wrong codesage_redis redis-cli ping
```

### Interview Q&A

**Q: How do you keep this stack from interfering with other Compose projects
on the same machine?**
A: Four layers. A fixed project name, so Compose commands only see this
project's containers. Explicit `codesage_` names on every container, volume
and network, with no `external` resources. Own host ports, published on
127.0.0.1 only. And exact image tags, so a pull can never move a tag another
project depends on. Memory and CPU limits stop it from starving neighbours.
Unit tests check all of this on every run.

**Q: Why not simply write `redis-server --requirepass ${REDIS_PASSWORD}`?**
A: Compose would paste the password into the command line. Command lines are
visible in `docker ps --no-trunc`, `docker inspect`, the process list and
any log that records the command. Instead the password stays an environment
variable and reaches Redis through standard input.

**Q: What is the difference between a container being "running" and
"healthy", and why does it matter?**
A: "Running" means the main process exists. "Healthy" means a check inside
the container got a correct answer. PostgreSQL needs several seconds to
initialise; an API that starts on "running" would crash on its first query.
`depends_on: condition: service_healthy` and `up --wait` both wait for the
real signal.

### Gotchas

- `docker compose config` prints the resolved file **including the values
  from .env**. Always add `--quiet`.
- `POSTGRES_PASSWORD` is applied only when the data volume is empty. Changing
  it in `.env` later does not change the database password.
- A `$` in a `.env` value is expanded by Compose. Use letters and digits only
  for passwords; that also keeps them safe inside connection URLs.
- Container environment variables are readable through `docker inspect` by
  anyone with Docker access on the machine. That is the same trust boundary
  as the `.env` file. The passwords are kept out of command lines, logs and
  health output, not out of the environment.
- During first-time setup the PostgreSQL image runs a temporary server on a
  Unix socket only. A healthcheck through the socket would report "ready"
  too early, hence `pg_isready -h 127.0.0.1`.
- The Redis image drops root only when its command is `redis-server`. Because
  this service starts through `sh`, it sets `user: redis` itself.
- Older `redis-cli` versions exit with code 0 even when the server answers
  with an error, so the healthcheck tests for the text `PONG` instead of
  trusting the exit code.
- Windows PowerShell 5.1 strips double quotes inside arguments passed to
  programs such as `docker`. In `docker exec ... sh -c '...'` avoid inner
  double quotes; write a nested single quote as `''`.
- Networks and volumes used only by `prod` services are not created by a
  plain `up`. Seeing only `codesage_backend` in development is correct.

## 2026-12-23 - Phase 0.3: core settings, logging, errors, health

### Built

The first running version of the API. It has no feature yet, only the
foundation every later route stands on:

- **Settings**: one validated, read-only object for all configuration,
  including the LLM token caps and the three budgets. Bad configuration stops
  the process at startup with the name of the setting, never its value.
- **Structured logging**: every line is a set of key/value pairs, carries the
  request id, and passes through two filters that remove secrets, code-like
  fields and exception messages.
- **Request id**: every response has an `X-Request-ID` header; the same id is
  on every log line of that request and inside every error body.
- **One error shape** for every failure:
  `{"error": {"code", "message", "request_id", "details"}}`.
- **`GET /api/v1/health`** (is the process alive?) and
  **`GET /api/v1/ready`** (can it reach PostgreSQL and Redis?).

Result of the checks: ruff clean, mypy --strict clean (28 files), 187 tests
pass (105 new). Manually verified against the real containers: health and
readiness answer, query strings stay out of the log, readiness turns 503 when
Redis is stopped and recovers, bad configuration is refused.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/core/config.py` | `Settings` (pydantic-settings), its validators, and the cached `get_settings()`. |
| `backend/src/app/core/errors.py` | `AppError` and its subclasses (404, 409, 503), plus the pydantic models of the error body. |
| `backend/src/app/core/logging.py` | `configure_logging()` and the two filters `sanitize_exception` and `redact_sensitive_fields`. |
| `backend/src/app/core/database.py` | Builds the async SQLAlchemy engine; `ping_database()` runs `SELECT 1`. |
| `backend/src/app/core/redis_client.py` | Builds the Redis client; `ping_redis()`. Named `redis_client` so it cannot be confused with the `redis` package. |
| `backend/src/app/services/health.py` | `check_readiness()`: runs the checks at the same time, each with a 2-second limit. Knows nothing about HTTP. |
| `backend/src/app/api/middleware.py` | `RequestContextMiddleware`: request id, request log line, last-resort 500. |
| `backend/src/app/api/error_handlers.py` | Turns `AppError`, HTTP errors and validation errors into the error shape. |
| `backend/src/app/api/responses.py` | `error_response()`: the one place that builds the error JSON. |
| `backend/src/app/api/deps.py` | FastAPI dependencies: engine, Redis client, the readiness checks. |
| `backend/src/app/api/routes/health.py` | The two routes and their response models. |
| `backend/src/app/main.py` | `create_app()` (the app factory) and `lifespan` (startup and shutdown). |
| `backend/src/app/__main__.py` | `python -m app`: validates settings, then starts uvicorn. |
| `backend/tests/conftest.py` | Fixtures. `_isolate_settings` keeps every test away from `.env` and the shell environment. |
| `backend/tests/test_config.py` | 41 tests: defaults, validators, secrets never shown, `.env.example` agrees with the code. |
| `backend/tests/test_logging.py` | 31 tests: redaction, exception sanitising, library loggers, access log off. |
| `backend/tests/test_api.py` | 22 tests: routes, request id, error shape, nothing sensitive in the log. |
| `backend/tests/test_infrastructure.py` | 11 tests: engine and Redis construction, readiness with fake checks. |
| `backend/pyproject.toml` | Runtime dependencies, pytest-asyncio settings, pydantic mypy plugin, poe task `dev`. |
| `.env.example` | Adds the app, log, host, LLM and budget settings with their defaults. |
| `README.md` | "Running the API" section. |

### How it works

Startup (`uv run poe dev`):

1. poe changes into the repository root and runs `python -m app`.
2. `__main__.py` calls `get_settings()`. pydantic-settings reads the
   environment and `.env`, converts every value to its declared type and runs
   the validators. On failure the program prints `field: rule` lines and
   exits with code 1.
3. uvicorn is started with the *import string* `app.main:create_app` and
   `factory=True`, with its own access log and log config switched off.
4. `create_app()` configures logging, creates the FastAPI object, adds the
   middleware, registers the error handlers and mounts the health router
   under `/api/v1`.
5. `lifespan` runs once before the first request: it configures logging
   again (see Gotchas), creates the database engine and the Redis client and
   stores both on `app.state`. After the last request it closes them.

One request, `GET /api/v1/ready`:

1. `RequestContextMiddleware` takes the caller's `X-Request-ID` if it looks
   safe (8-64 characters from `A-Z a-z 0-9 . _ -`), otherwise creates a new
   one. It binds the id to structlog's context variables.
2. FastAPI resolves the route's dependencies: `get_readiness_checks` returns
   a dict of two functions, one per data store.
3. The route calls `check_readiness()`. It starts both checks at once with
   `asyncio.gather` and wraps each in `asyncio.wait_for(..., 2.0)`. A check
   passes if it returns, and fails if it raises or times out.
4. The route answers 200 `ready` or 503 `not_ready` with one `ok`/`failed`
   entry per check.
5. On the way out the middleware adds the `X-Request-ID` header and writes
   one `request_finished` line: method, path, status, duration.

The path of a log line:

1. `log.info("event", key=value)` creates an *event dict*.
2. It passes through the processor chain: merge the context variables
   (request id), add level, logger name and timestamp, then
   `sanitize_exception`, then `redact_sensitive_fields`.
3. The standard library handler renders it as JSON (production) or as a
   readable line (local).
4. Lines from libraries (uvicorn, SQLAlchemy, asyncpg) enter the same chain
   through `foreign_pre_chain`, so they get the same two filters.

What the two filters do:

- `sanitize_exception` replaces a logged exception by its type, the code
  locations of its last 12 frames (`module:line in function`) and the types
  of the exceptions that caused it. The message is dropped, because driver
  and HTTP errors often quote SQL, URLs or credentials. Only messages of our
  own `AppError` are kept: we wrote them, so we know what is in them.
- `redact_sensitive_fields` replaces a value by `[REDACTED]` when its key
  contains a secret word (password, token, secret, authorization, cookie,
  api_key, ...) or is exactly a content word (code, diff, patch, prompt,
  content, body, query, ...). Numbers and booleans are kept, so
  `token_count=812` survives.

### Key concepts

- **pydantic-settings**: a pydantic model whose values come from environment
  variables and a `.env` file. Types are converted and validated once, at
  startup.
- **`SecretStr`**: a string type whose `repr` and `str` print `**********`.
  The real value needs an explicit `.get_secret_value()`, so a secret cannot
  reach a log or an error message by accident.
- **Fail fast**: refuse to start with wrong configuration instead of failing
  on the first request that needs it.
- **Cross-field validation** (`model_validator`): rules that compare several
  settings, for example "per-call cap must not exceed per-run cap".
- **App factory**: a function that builds the app, instead of a module-level
  `app = FastAPI()`. Importing the module has no side effects, and each test
  can build its own app with its own settings.
- **Lifespan**: FastAPI's startup/shutdown hook. Resources are created
  before the first request and closed after the last one.
- **Dependency injection** (`Depends`): a route declares what it needs;
  FastAPI supplies it. Tests replace a dependency with
  `app.dependency_overrides`, without patching.
- **ASGI middleware**: code wrapped around the whole application. A *pure*
  ASGI middleware works on the raw `scope`, `receive`, `send` and has less
  overhead and fewer surprises than Starlette's `BaseHTTPMiddleware`.
- **Context variables** (`contextvars`): a value that belongs to the current
  async task. Two requests handled at the same time each see their own
  request id.
- **Structured logging**: log events are data (key/value), not sentences.
  They can be filtered, searched and redacted by key.
- **Liveness vs readiness**: liveness asks "is the process running?" and
  never touches a dependency. Readiness asks "can it do its job right now?".
- **Connection pool and `pool_pre_ping`**: the engine keeps a few open
  database connections and tests one before handing it out, so a connection
  the server closed is replaced instead of causing an error.
- **API versioning** (`/api/v1`): a later incompatible API can live next to
  this one under `/api/v2`.

### Decisions

- **Exception messages are never logged; type and code location are.**
  *Rejected alternative:* log the full traceback and mask known secrets in
  it with patterns. It is more convenient when debugging, but a pattern
  only catches what somebody thought of, and a missed case puts a credential
  or source code in the log. Dropping the message cannot leak.
- **Redaction works on key names** and runs on every line, including lines
  from libraries. It is a safety net, not the main rule: the main rule is to
  log ids and counts only.
- **Unhandled errors end in the middleware**, which logs them and answers a
  generic 500. They are not re-raised, so uvicorn never prints a traceback.
- **uvicorn's access log is off**; the middleware's own request line replaces
  it and contains the path without the query string. OAuth codes and state
  values travel in the query string.
- **HTTP errors answer with the standard phrase** ("Not Found"), not with
  the text an exception carried.
- **Validation errors name the field and the rule, never the value** the
  caller sent. `hide_input_in_errors=True` does the same for settings.
- **Settings are frozen**: nothing can change a limit or a budget at run
  time by assigning to the settings object.
- **`OPENAI_LIVE` defaults to false** and nothing in this step reads it yet.
- **Money settings are `Decimal`**, not `float`: `0.1 + 0.2` is not `0.3`
  in binary floating point.
- **Readiness reports only `ok` or `failed`** per check. The reason goes to
  the log as an exception type. A public endpoint must not describe the
  infrastructure.
- **`httpx` and `httpcore` log at WARNING and above.** At INFO, httpx logs
  every outgoing request with its full URL.
- **API docs at `/api/docs`, not in production.**
- **Approved additions to the stack:** `uvicorn`, `asyncpg`, `redis`,
  `httpx` (dev only).

### Commands (PowerShell)

```powershell
# Inside backend/
uv sync
uv run poe lint
uv run poe test
uv run poe up            # PostgreSQL and Redis
uv run poe dev           # API on http://127.0.0.1:8100, Ctrl+C to stop

# In a second terminal
curl.exe -s -i http://127.0.0.1:8100/api/v1/health
curl.exe -s http://127.0.0.1:8100/api/v1/ready
curl.exe -s -i http://127.0.0.1:8100/api/v1/nope

# Send your own request id and find it in the log
curl.exe -s -i -H "X-Request-ID: my-trace-0001" http://127.0.0.1:8100/api/v1/health

# Readiness reacts to a stopped dependency
docker stop codesage_redis
curl.exe -s -i http://127.0.0.1:8100/api/v1/ready
docker start codesage_redis

# Bad configuration is refused
$env:LLM_REASONING_EFFORT_REVIEW = "xhigh"; uv run poe dev; Remove-Item Env:LLM_REASONING_EFFORT_REVIEW
```

### Interview Q&A

**Q: Why two endpoints, `/health` and `/ready`? Is one not enough?**
A: They answer different questions for different consumers. Liveness says
the process is running; if it fails, the fix is a restart. Readiness says the
dependencies are reachable; if it fails, the fix is to stop sending traffic
and wait. If liveness also checked the database, a short database outage
would make the orchestrator restart every API container, which helps nothing
and makes recovery slower.

**Q: How do you make sure secrets and user code never end up in the logs?**
A: In layers. Secrets are `SecretStr`, so printing them shows asterisks. The
access log is off and the request line contains the path without the query
string. Exceptions are logged as type and code location, without their
message. A redaction processor masks values under sensitive keys, and all of
this also applies to library loggers because they share one processor chain.
Tests send secrets through each of these paths and assert the output does
not contain them.

**Q: Why an app factory instead of a global `app` object?**
A: A global app is built when the module is imported, with whatever
configuration the environment happens to hold. With `create_app(settings)`
each test builds a fresh app with explicit settings, nothing is shared
between tests, and importing the module does nothing. Connections are opened
in the lifespan, not at import, so they are also closed properly.

### Gotchas

- uvicorn applies its own logging configuration when it starts, which turns
  its access log back on. `log_config=None` and `access_log=False` cover
  `poe dev`; calling `configure_logging()` again inside `lifespan` covers a
  server started by hand with uvicorn's defaults.
- With `reload=True` uvicorn must be given an import string, not an app
  object: it re-imports the app in a new process after each change.
- `asyncio.wait_for` raises `TimeoutError`, whose message is empty. The log
  shows `error_type=TimeoutError`; that is the full information.
- A log key named `code` would be redacted as content. The error code is
  therefore logged as `error_code`.
- Redaction is key-based. A secret placed in the event text itself, or under
  a harmless key, is not caught. Never build log text from values.
- Tests must not read `.env`. The autouse fixture sets `env_file` to `None`
  and removes every settings variable from the environment before each test.
- `get_settings()` is cached. A test that changes the environment has to
  call `get_settings.cache_clear()`; the fixture does it.
- redis-py's `ping()` is typed as "awaitable or plain value". The code
  checks with `inspect.isawaitable` instead of silencing the type checker.
- `POSTGRES_HOST` is `127.0.0.1`, not `localhost`. On Windows `localhost`
  can resolve to IPv6 first, and the container port is published on IPv4.
- PowerShell: use `curl.exe`. Plain `curl` is an alias for
  `Invoke-WebRequest` in Windows PowerShell 5.1.

## 2026-12-23 - Phase 0.4: pre-commit, coverage, test database, CI

### Built

The quality gates. From now on a mistake is stopped at one of three points:
when it is committed, when the tests run, or when the pull request is
checked on GitHub.

- **Pre-commit hooks**: 16 checks that run on `git commit`. They refuse
  `.env` and key files, scan for secrets, fix whitespace and line endings,
  and run ruff, mypy, ESLint and the TypeScript check.
- **Secret detection**: detect-secrets with an empty baseline. A deliberate
  dummy value is marked where it stands; nothing is hidden in a list.
- **Coverage**: pytest-cov with branch coverage on the `app` package and a
  gate at 80%. Measured: **97.54%** (419 statements, 6 missed; 68 branches).
- **Test database**: a throwaway PostgreSQL in its own Compose project, with
  fixtures that refuse every other database and undo each test's changes.
- **CI**: one GitHub Actions workflow with four jobs: hygiene, backend,
  frontend and an ARM64 image build.
- **Backend image**: a minimal two-stage, non-root Dockerfile, so the ARM64
  job has something real to build.

Result of the checks: ruff clean, mypy --strict clean (34 files), 315 tests
pass (128 new), all hooks pass, frontend lint, test and build pass. A
mutation check broke 25 rules on purpose; the guard tests caught all 25.
The image builds for amd64 and, under emulation, for arm64. Manually
verified: database tests fail clearly without the database and pass with
it, the test container has no mounts and its own network, removing it
leaves the development containers running, hooks install and pass.

Not verified before the push: the workflow itself. It can only run on
GitHub.

### Files

| File | Purpose |
|------|---------|
| `.pre-commit-config.yaml` | The hooks: forbidden files, detect-secrets, file hygiene, backend lint and types, frontend lint and types. |
| `.secrets.baseline` | detect-secrets settings (which detectors, which files to skip). Its list of accepted findings is empty and must stay empty. |
| `backend/docker-compose.test.yml` | The test database: project `codesage_test`, container `codesage_postgres_test`, port 55433, tmpfs data, no variables. |
| `backend/tests/support/database.py` | Test database constants, the two guards, automatic `db` marking and `rollback_session`. |
| `backend/tests/conftest.py` | Adds the fixtures `db_engine` and `db_session`. |
| `backend/tests/test_database.py` | 21 tests: 16 for the guard (no database needed), 5 against the real test database. |
| `backend/tests/test_compose_test_file.py` | 29 guard tests for the test Compose file and the poe tasks. |
| `backend/tests/test_ci_workflow.py` | 38 guard tests for the workflow and the coverage gate. |
| `backend/tests/test_precommit_config.py` | 39 guard tests for the hooks, the baseline, the Dockerfile and `.dockerignore`. |
| `backend/Dockerfile` | Stage `builder` installs from `uv.lock`; stage `runtime` gets only the virtual environment and runs as user 10001. |
| `backend/.dockerignore` | Allowlist: only `pyproject.toml`, `uv.lock`, `README.md` and `src/` enter the build. |
| `.github/workflows/ci.yml` | The four CI jobs. |
| `backend/pyproject.toml` | Dev dependencies, `[tool.coverage]`, marker `db`, `pythonpath`, six new poe tasks. |
| `README.md`, `.env.example`, `CLAUDE.md` | Document the test database, the hooks, CI and port 55433. |

### How it works

What happens on `git commit`:

1. Git runs `.git/hooks/pre-commit`, a small script that `pre-commit
   install` wrote. It starts pre-commit.
2. pre-commit lists the *staged* files and gives each hook the files that
   match its `files` pattern. A hook with no matching file is skipped.
3. `forbid-secret-files` has `language: fail`: if any staged file name
   matches (`.env`, `*.pem`, `*.key`, `id_rsa`, ...), the commit stops.
4. `detect-secrets` reads the staged files and looks for things shaped like
   secrets. Any finding that is not in the baseline stops the commit.
5. The hygiene hooks come from a pinned external repository. Some of them
   *fix* the file (whitespace, line endings) and then fail, so the fix can
   be reviewed and staged.
6. The local hooks call `uv run --locked ...`, so ruff and mypy are exactly
   the versions in `uv.lock`, the same as `poe lint` and CI.
7. Only if every hook passes does git create the commit.

What happens in one database test:

1. pytest collects the tests. A hook in `conftest.py` adds the marker `db`
   to every test that uses `db_engine` or `db_session`.
2. `db_engine` builds an engine with the app's own `create_engine()`, from
   explicit test values.
3. Guard 1, before any connection: `assert_safe_test_database(engine.url)`
   compares host, port, user and database with an allowlist.
4. Guard 2, after connecting: the server is asked for `current_database()`
   and `current_user`.
5. If the database is not reachable, the test *fails* with a message that
   names `uv run poe test-up`.
6. `db_session` opens one connection, begins a transaction and gives the
   test a session bound to it. When the test ends, the transaction is
   rolled back. A `commit()` inside the test only releases a savepoint.

What happens on a pull request:

1. GitHub starts the four jobs at the same time, each on a fresh machine.
2. `hygiene` runs the pre-commit hooks on every tracked file.
3. `backend` installs from `uv.lock`, runs `poe lint`, starts the test
   database from the same Compose file, and runs `poe test-cov`.
4. `frontend` runs `npm ci`, ESLint, Vitest and the production build.
5. `arm64-build` runs on an ARM64 machine and builds the Dockerfile. The
   last `RUN` step of the Dockerfile imports the application, so a
   dependency that does not work on ARM64 fails the build.
6. A red job blocks nothing by itself; a branch protection rule on `main`
   is what makes it mandatory (set in the repository settings).

### Key concepts

- **Git hook**: a script git runs at a fixed moment. `pre-commit` runs
  before the commit exists and can cancel it.
- **pre-commit (the tool)**: manages hooks from a config file, so every
  clone runs the same checks. `repo: local` hooks use tools already
  installed; other repos are downloaded at a pinned version.
- **Secret scanning and baseline**: a scanner cannot know intent, only
  shape (key prefixes, high randomness, names like `password`). The
  baseline is the list of findings already judged harmless. Ours is empty.
- **Inline allowlist** (`pragma: allowlist secret`): marks one line as a
  known false positive, visibly, in the place a reviewer reads.
- **Line vs branch coverage**: line coverage asks "did this line run?".
  Branch coverage also asks "did this `if` go both ways?". An `if` without
  `else` can have 100% line coverage and only half its behaviour tested.
- **Coverage gate** (`fail_under`): the test run fails below the number, so
  coverage cannot erode without someone noticing.
- **Transaction rollback fixture**: every test runs inside a transaction
  that is never committed. Tests are isolated and fast, because nothing has
  to be deleted afterwards.
- **Savepoint**: a named point inside a transaction to roll back to. It lets
  code under test call `commit()` while the outer transaction stays open.
- **tmpfs**: a file system in memory. Fast, and empty again after a restart.
- **Allowlist vs denylist**: a denylist names what is forbidden and misses
  whatever nobody thought of. An allowlist names what is permitted and
  refuses the rest. Used here for the test database target, the Docker
  build context, the CI runners and the action publishers.
- **Pinning an action to a commit SHA**: a tag such as `v7` is a movable
  label; whoever controls the action's repository can point it at new code.
  A 40-character SHA always means the same code.
- **Least-privilege token**: `permissions: contents: read` gives the
  workflow's automatic token read access only.
- **Multi-stage build**: the first stage has the build tools; the final
  image copies only the result. Smaller image, fewer things to attack.
- **Guard test**: a unit test that reads a configuration file and fails
  when a rule is broken. It turns a written rule into an enforced one.
- **Mutation check**: break a rule on purpose and see whether a test fails.
  It tests the tests.

### Decisions

- **The test database is its own Compose project in its own file.**
  *Rejected alternative:* a `test` profile inside `docker-compose.yml`, as
  first planned. Every command on that file makes Compose resolve the
  required passwords, so it would need the real `.env`; and commands on the
  same project (`down`) could stop the development containers. A separate
  project with no variables has neither problem.
- **Also rejected:** a second database inside the development container
  (shares the server, the volume and the superuser with real data), and
  SQLite (does not behave like PostgreSQL for `UPDATE ... RETURNING` and
  row locks, which the budget reservations depend on).
- **A fixed, labelled dummy password** for the test database, committed.
  Tests must not read `.env` and CI has none. It protects an empty,
  memory-only database that listens on 127.0.0.1.
- **The guard is an allowlist** of host, port, user and database, checked
  before connecting, plus a question to the server after connecting.
- **Database tests fail when the database is down; they do not skip.** A
  skipped test looks green.
- **`db_engine` is created per test.** pytest-asyncio gives each test its
  own event loop, and an asyncpg connection belongs to the loop that opened
  it.
- **The baseline stays empty.** Exceptions are inline, next to a
  `DUMMY, TEST-ONLY` comment; a test fails if one is missing that label or
  appears in application code.
- **Tests are not a pre-commit hook.** Slow hooks get bypassed with
  `--no-verify`. Tests run in CI.
- **CI uses the same Compose file for its database** as a developer machine,
  not a separate service definition that could drift.
- **ARM64 on a native ARM64 runner**, not emulation: faster, and free for
  public repositories. The job is skipped if the repository becomes
  private, so it can never cost money.
- **The import check is a `RUN` step of the Dockerfile**, so "the build
  succeeded" already means "the app imports on this CPU".
- **Coverage gate at 80%**, the Phase 12.3 target, from the first day.
- **Approved additions:** port 55433; the hook repository
  `pre-commit/pre-commit-hooks`; the actions `actions/checkout`,
  `astral-sh/setup-uv` and `actions/setup-node`; a minimal Dockerfile ahead
  of Phase 13.1.

### Commands (PowerShell)

```powershell
# Inside backend/
uv run poe test-up        # start the test database
uv run poe test           # all tests
uv run poe test-cov       # all tests + coverage, fails below 80%
uv run poe test-unit      # only tests that need no database
uv run poe test-down      # remove the test database

uv run pytest tests/test_database.py -v      # one file, one line per test
uv run pytest -m db                          # only the database tests

uv run poe hooks-install  # once per clone
uv run poe hooks          # every hook on every tracked file

# From the repository root: one hook, or a scan of one file
uv run --project backend pre-commit run detect-secrets --all-files
uv run --project backend detect-secrets-hook --baseline .secrets.baseline README.md

# Build the backend image; the last step prints "import ok"
docker build -t codesage_backend:local backend

# After pushing: watch the CI run of the current branch
gh pr checks --watch
```

### Interview Q&A

**Q: How do you make sure tests can never touch a real database?**
A: Three layers. Physically, the test database is a different container in
a different Compose project, with its own network and port, no volume and
its data in memory. In code, the fixture checks the connection target
against an allowlist before it connects and asks the server who it is
afterwards. And tests cannot even obtain real credentials: a fixture
removes every settings variable from the environment and disables the
`.env` file, so they only ever hold dummy values.

**Q: What does 97% coverage tell you, and what does it not?**
A: It tells me which code the tests executed, including both outcomes of
each branch. It does not tell me the assertions are any good: a test that
calls a function and checks nothing still counts. So I use coverage to find
untested code, not as proof of quality, and I check the tests themselves
differently: for the guard tests I broke 25 rules on purpose and confirmed
each one made a test fail.

**Q: Why pin GitHub Actions to a commit SHA instead of a version tag?**
A: A workflow runs third-party code with access to my repository. A tag can
be moved to different code after I reviewed it; that has happened in real
supply-chain attacks. A commit SHA cannot change. Together with a read-only
token and no secrets in the workflow, even a malicious action or a pull
request from a fork has very little to take.

### Gotchas

- PyYAML reads the workflow key `on` as the boolean `True` (YAML 1.1). The
  triggers are under `workflow[True]`.
- `pre-commit run --all-files` only sees files git tracks. Brand-new files
  are checked once they are staged.
- A fixing hook (whitespace, line endings) fails the first time and passes
  the second time, because it changed the file. Stage the fix and commit
  again.
- A file whose line endings a hook normalised can show as modified in
  `git status` although `git diff` is empty. `git add` clears it.
- On Windows, detect-secrets writes file paths with backslashes into the
  baseline, which would not match on Linux CI. With an empty result list
  the problem cannot occur.
- `detect-secrets` flagged a *comment* containing the word "passwords".
  Keyword detection works on shape, not meaning.
- pytest runs here with `--import-mode=importlib`, so test files cannot
  import their neighbours. `pythonpath = ["tests"]` makes `tests/support/`
  importable.
- `pytest.fail()` inside an `except` block prints the original exception
  as well. Remember the problem, leave the block, then fail.
- On Windows a refused connection takes about two seconds per attempt, so
  five database tests without the database take about ten seconds.
- tmpfs memory counts toward the container's memory limit. PostgreSQL's
  WAL size is capped so the data directory stays inside it.
- `docker compose down` acts on a whole project. That is safe for
  `codesage_test`, and the reason the test database is not part of the
  `codesage` project.
- `uv run --directory backend` changes the working directory;
  `uv run --project backend` does not. The secret hook needs the second,
  because it receives file names relative to the repository root.
- Each emulated ARM64 build on an amd64 machine is slow. CI uses a real
  ARM64 runner.

## 2026-12-23 - Phase 0 recap

Phase 0 built no feature. It built the ground every feature will stand on:
a repository layout, local infrastructure, a running API skeleton and the
gates that keep quality and secrets under control.

### Technologies and why

Each line: what it is, why it was chosen, how it works, what it connects to.

**Packaging and tasks**

- **uv**: Python package and environment manager. Chosen for speed and for
  a real lockfile. Reads `pyproject.toml`, writes `uv.lock`, builds `.venv`.
  Everything else is started through `uv run`, including in CI and in the
  Dockerfile, so all three use identical versions.
- **uv_build + src layout**: turns `backend/src/app` into an installed
  package. Tests import the installed package, as production does.
- **poethepoet (poe)**: named tasks in `pyproject.toml`. Replaces a
  Makefile, which PowerShell cannot run. CI calls the same tasks as a
  developer, so "passes locally" and "passes in CI" mean the same thing.
- **npm + package-lock.json**: the same idea for the frontend; `npm ci`
  installs exactly the lockfile.

**Backend**

- **FastAPI**: the web framework. Routes are functions, inputs and outputs
  are pydantic models, dependencies are injected. Built by the app factory
  `create_app()`.
- **uvicorn**: the ASGI server that runs the FastAPI app. Its own access
  log is switched off; our middleware logs requests instead.
- **Pydantic v2 + pydantic-settings**: validation. One `Settings` object
  holds all configuration, converted and checked at startup. Every other
  module receives settings; none reads the environment itself.
- **SQLAlchemy 2 (async) + asyncpg**: database toolkit and PostgreSQL
  driver. In this phase only the engine and a `SELECT 1` exist; models and
  Alembic migrations arrive in Phase 1.4.
- **redis-py (async)**: the Redis client. Only a `PING` so far; token cache
  and job queue come in Phase 1.
- **structlog**: structured logging. Events are key/value data that pass
  through processors; two of ours remove exception messages and sensitive
  fields. Library logs go through the same chain.

**Frontend**

- **React 18 + Vite + TypeScript**: one page so far. Vite serves modules on
  demand in development and bundles for production; TypeScript runs in
  strict mode. The dashboard is Phase 11.

**Infrastructure**

- **Docker Compose**: describes the containers. Two projects: `codesage`
  (PostgreSQL 16 and Redis 7 for development, plus the production skeleton
  behind a profile) and `codesage_test` (the throwaway test database).
- **PostgreSQL 16**: the system of record. Chosen for transactions and row
  locking, which the budget reservations in Phase 4 depend on.
- **Redis 7**: cache and queue backend, configured never to evict, so a
  queued job is never dropped silently.
- **Dockerfile (multi-stage)**: builds the backend image from `uv.lock`,
  non-root. Exists now so ARM64 problems surface early.

**Quality**

- **ruff**: linter and formatter, including the bandit security rules.
- **mypy --strict**: static type checking of sources and tests.
- **pytest, pytest-asyncio, pytest-cov, httpx**: test runner, async test
  support, coverage, and an in-process HTTP client that calls the app
  without a server.
- **ESLint, Vitest, jsdom, Testing Library**: the same roles for the
  frontend.
- **PyYAML guard tests**: read Compose files, the workflow and the hook
  config as data and enforce the project's rules on them.
- **pre-commit + detect-secrets**: checks at commit time.
- **GitHub Actions**: runs all of the above on every pull request.

### Architecture after this phase

```
Developer machine                               GitHub
-----------------                               ------
git commit --> pre-commit hooks                 pull request --> CI
                                                  hygiene | backend
uv run poe dev                                    frontend | arm64-build
  uvicorn (127.0.0.1:8100)
    RequestContextMiddleware   request id, request log, last-resort 500
    error handlers             one error shape
    /api/v1/health             process is alive
    /api/v1/ready              asks PostgreSQL and Redis
        |                |
        v                v
  codesage_postgres   codesage_redis        Compose project `codesage`
  127.0.0.1:55432     127.0.0.1:56379       network codesage_backend

uv run poe test
  pytest --> codesage_postgres_test          Compose project `codesage_test`
             127.0.0.1:55433, tmpfs          network codesage_test
```

Code layout: `api` (HTTP only) calls `services` (logic), which will call
`repositories` (database access) built on `models`. `core` holds settings,
logging, errors and the connection factories. `llm` is empty and will be
the only package allowed to talk to OpenAI. In this phase one path runs
through the layers: route `ready` -> service `check_readiness` -> `core`
ping functions.

Request flow: middleware assigns the request id -> FastAPI validates and
resolves dependencies -> route -> service -> response -> middleware adds
the header and writes one log line.

### Security notes

- **Secrets stay out of the repository.** `.gitignore`, a hook that refuses
  secret file types even with `git add -f`, detect-secrets on every commit
  and again in CI on every file.
- **Secrets stay out of the logs.** `SecretStr`, no access log, no query
  strings, no exception messages, key-based redaction, also for library
  loggers. Known limit: a secret written into the log text itself is not
  caught; a log audit in Phase 6.4 addresses that.
- **Secrets stay out of command lines.** Container passwords travel as
  environment variables and through standard input, never as arguments.
- **Errors reveal nothing.** A fixed error shape, generic 500, validation
  errors without the submitted value, readiness without reasons.
- **Isolation from other projects.** Own Compose project names, `codesage_`
  prefixes, own ports on 127.0.0.1 only, exact image tags, memory and CPU
  limits, `no-new-privileges`. No task deletes volumes or prunes.
- **Network design is already in place** for later phases: the public entry
  point and the sandbox side have no network path to the database, and the
  sandbox network has no route out.
- **Tests cannot reach real data.** Separate container, allowlist guard,
  no access to `.env`.
- **CI is least-privilege.** Read-only token, no secrets, actions pinned to
  commit SHAs from an allowlist of publishers, no `pull_request_target`.
- **The image is non-root** and built from an allowlisted build context.
- **Every rule above has a test.** The rules are not only written down.

### Cost notes

- **Money spent in Phase 0: none.** No paid service is used.
- **OpenAI: no call is possible.** `OPENAI_LIVE` defaults to false, no code
  reads it yet, there is no OpenAI client and no API key anywhere. The CI
  workflow sets no OpenAI variable, and a test enforces that.
- **Budgets and token caps exist as validated settings** (0.40 USD per day,
  4.00 USD per month, 0.50 USD per account per month; 12,000 input and
  2,000 output tokens per call). They are enforced from Phase 4 on.
- **GitHub Actions: free.** Standard runners are free for public
  repositories. The ARM64 job skips itself if the repository becomes
  private. Larger runners are rejected by a test.
- **Local resources are capped.** Development containers may use at most
  640 MB together, the test database 256 MB, so the Docker VM shared with
  other projects is not starved.

### What I should be able to explain in an interview

1. Why a monorepo with a `src` layout, and what a lockfile guarantees.
2. How one configuration object is validated at startup and why the
   process refuses to start when it is wrong.
3. What an app factory, a lifespan and dependency injection are, and how
   they make the app testable.
4. The difference between liveness and readiness, and why liveness must
   not check the database.
5. How a request id travels through context variables into every log line.
6. The layers that keep secrets and user code out of logs, and the limit
   of key-based redaction.
7. How Compose project names, explicit resource names, loopback-only ports
   and pinned images isolate one stack from another on the same machine.
8. Why a password must not be a command-line argument, and how `$$` and
   standard input avoid that.
9. "Running" versus "healthy", and what a healthcheck really proves.
10. How the transaction rollback fixture isolates tests, and what a
    savepoint is for.
11. Why the test database guard is an allowlist and has two steps.
12. Line coverage versus branch coverage, and what coverage cannot show.
13. What pre-commit hooks are for, and why tests are not one of them.
14. Why CI actions are pinned to SHAs, why the token is read-only, and
    what `pull_request_target` would risk.
15. Why development is amd64 and production ARM64, and how the pipeline
    catches an architecture problem early.
16. What a guard test is, and how a mutation check proves it works.

## 2026-12-23 - Phase 1.1: GitHub App authentication and token cache

### Built

CodeSage can now prove to GitHub who it is and obtain a credential for one
installation, without a human in the loop.

- **Private key handling**: the key is read from a file outside the
  repository, validated (unencrypted PEM, RSA, at least 2048 bits) and
  wrapped in an object that cannot be printed, pickled or read back.
- **App JWT**: a token signed with the key (RS256), valid for nine minutes,
  never stored.
- **Installation access token**: the JWT is exchanged at GitHub for a
  one-hour token that belongs to one installation of the App.
- **Redis cache**: tokens are kept until five minutes before they expire.
  The cache key contains the installation and a fingerprint of the scope
  (repositories and permissions), so tokens of different scopes can never
  share an entry.
- **Test Redis**: a second throwaway container in the `codesage_test`
  project, with a guard that refuses every other Redis before anything is
  deleted.
- **No real GitHub in tests**: every HTTP request a test did not mock fails.
- **`uv run poe github-check`**: a manual check against the real App that
  prints names, ids and expiry times, never a credential.

Result of the checks: ruff clean, mypy --strict clean (52 files),
**482 tests pass** (167 new; 2 more new ones are POSIX-only and run in CI),
measured coverage **98.01%** (877 statements, 11 missed; 180 branches),
all 16 hooks pass. A mutation check broke 23 rules on purpose and the tests
caught all 23. Manually verified against a real development GitHub App: the
JWT was accepted, a token was issued and the second request was answered
from Redis.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/github/__init__.py` | Layer rule: the only package that talks to GitHub. |
| `backend/src/app/github/errors.py` | Our own error types. Their messages never contain a credential or a response body. |
| `backend/src/app/github/app_key.py` | `load_app_private_key` and the `AppPrivateKey` wrapper. The only module that reads the key file and signs. |
| `backend/src/app/github/app_jwt.py` | `create_app_jwt`: the three claims `iss`, `iat`, `exp`. |
| `backend/src/app/github/tokens.py` | `TokenScope` (which repositories, which permissions) and `InstallationToken`. |
| `backend/src/app/github/token_cache.py` | `InstallationTokenCache`: get, set with expiry, delete all tokens of an installation. |
| `backend/src/app/github/client.py` | `GitHubAppClient`: the HTTP calls made as the App. The only module that imports githubkit. |
| `backend/src/app/github/app_auth.py` | `GitHubAppAuth.get_installation_token`: the whole flow. `build_github_app_auth` creates it from the settings. |
| `backend/src/app/github/check.py` | The manual check command. |
| `backend/src/app/core/config.py` | `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_PRIVATE_KEY_PATH` and their rules. |
| `backend/src/app/main.py`, `__main__.py`, `api/deps.py` | Build the service at startup, stop early on a bad key, hand it to code that needs it. |
| `backend/docker-compose.test.yml` | Adds `codesage_redis_test` on port 56380. |
| `backend/tests/support/redis.py` | Test Redis constants, the two guards, automatic `redis` marking. |
| `backend/tests/support/github.py` | Helpers for the mocked GitHub API. |
| `backend/tests/conftest.py` | Fixtures: `redis_client`, `http_mock` (autouse), a throwaway RSA key generated per test run. |
| `backend/tests/test_github_app_key.py` | 27 tests: loading the key, the location rule, the JWT. |
| `backend/tests/test_github_tokens.py` | 18 tests: scopes and cache keys (pure logic). |
| `backend/tests/test_github_client.py` | 34 tests: the request and every kind of answer. |
| `backend/tests/test_github_token_cache.py` | 18 tests against the real test Redis. |
| `backend/tests/test_github_app_auth.py` | 16 tests: the flow, with mocked GitHub and real test Redis. |
| `backend/tests/test_github_setup.py` | 28 tests: settings, startup, the check command, layer guards. |
| `backend/tests/test_redis_guard.py` | 18 tests: the guard (15 without Redis, 3 against the container). |
| `README.md`, `.env.example`, `CLAUDE.md` | Document the GitHub App setup, the two settings and port 56380. |

### How it works

A GitHub App has two identities. As **the App** it can only do
administrative things (list who installed it, request tokens). As **an
installation** it can work inside the repositories one account granted.
Getting from the first to the second is this step:

```text
get_installation_token(installation_id, scope)
  1. Redis GET  codesage:github:installation_token:v1:<id>:<scope hash>
        found and valid for more than 5 minutes  ->  return it
  2. sign a JWT with the private key      (proves "I am the App")
  3. POST /app/installations/<id>/access_tokens   Authorization: Bearer <JWT>
        body: the scope, or nothing for an unrestricted token
  4. Redis SET the answer, expiring 5 minutes before the token does
  5. return the token
```

**The key.** GitHub keeps the public half, we keep the private half. A
signature made with the private key can be checked with the public key, so
GitHub knows the JWT came from us without the key ever travelling.
`load_app_private_key` first resolves the path (follows symbolic links,
removes `..`), then refuses it if the real file or the written path lies
inside the repository. Only then is the file read.

**The JWT.** Three claims: `iss` is the App's client ID, `iat` is "issued
at" and is set 60 seconds in the past to survive a clock that runs
slightly fast, `exp` is nine minutes ahead (GitHub allows at most ten). A
new one is signed for every exchange; signing takes milliseconds and
storing it would only create one more secret to protect.

**The scope.** GitHub can issue a token that is narrower than the
installation: only some repositories, only some permissions. `TokenScope`
holds that request in a canonical form (sorted, validated) and can turn
itself into a SHA-256 fingerprint. Equal scopes give equal fingerprints
whatever the order they were written in; different scopes give different
ones. On every read the cache also compares the stored installation and
scope with the requested ones and deletes an entry that does not match.

**The cache.** Redis removes the entry by itself (`SET ... EX seconds`).
The expiry is set five minutes before the token's own, so a job that
starts with a cached token has time to finish.

**Errors.** githubkit's exceptions hold the request, and the request holds
the `Authorization` header. `client.py` therefore decides which of our own
errors fits, leaves the `except` block and raises it outside, so the new
error carries no reference to the library's exception.

### Key concepts

- **GitHub App**: an integration with its own identity, installed by
  accounts on chosen repositories, with fine-grained permissions.
- **Asymmetric signature (RS256)**: sign with a private key, verify with
  the public key. RS256 means RSA with SHA-256.
- **JWT**: three Base64 parts (header, claims, signature). It is signed,
  not encrypted: anyone can read the claims, nobody can change them.
- **Installation access token**: a short-lived (one hour) credential for
  one installation. Nothing long-lived ever leaves our machine.
- **Scope down / least privilege**: ask for a token that can do only what
  the job needs.
- **Cache key design**: everything that makes two values different must be
  part of the key, or one caller receives another caller's value.
- **Canonical form**: one single representation for things that mean the
  same, so they hash to the same value.
- **TTL (time to live)**: the store deletes the entry itself.
- **Refresh margin**: stop using a credential before it expires, not when.
- **Clock injection**: the service receives a function that returns "now",
  so a test can move time forward without waiting.
- **respx**: replaces the HTTP transport in tests; no request leaves the
  machine.
- **`SecretStr`**: a pydantic type that prints as `**********`.
- **`__slots__`**: no `__dict__` on the object, so `vars(key)` shows
  nothing.
- **`SCAN` instead of `KEYS`**: walk the key space in small steps instead
  of blocking Redis.

### Decisions

- **githubkit as HTTP client only; JWT, exchange and cache are our own
  code.** Rejected: githubkit's built-in App authentication, which signs
  and caches by itself. It would hide exactly the logic this step is about,
  its cache key and expiry rules would not be ours to design, and the
  per-scope isolation could not be tested directly.
- **The key is a file path, never a value in an environment variable.**
  Environment variables show up in `docker inspect`, crash reports and CI
  logs.
- **Resolve the path before checking where it is.** A check on the written
  path alone is defeated by a symbolic link or by `..`.
- **The scope is part of the cache key from the first day**, although
  CodeSage only requests unrestricted tokens so far. Adding it later would
  mean a period in which a wide token could be handed to a caller that
  asked for a narrow one.
- **The cache key holds a hash of the scope, not the scope.** Key names
  appear in monitoring tools and logs; repository ids should not.
- **The GitHub address is a constant, not a setting.** Every request
  carries a credential; a configurable address could send it elsewhere.
- **No automatic retries and no HTTP cache in the client.** Retries can
  sleep for minutes on a rate limit, and an HTTP cache would write
  responses that contain tokens. Retry policy arrives with the hardening
  phase.
- **A Redis failure is an error, not a cache miss.** Without the cache
  every job would request a new token and run into GitHub's rate limit.
- **A real throwaway Redis for tests instead of a fake.** Expiry, `SCAN`
  and key matching are Redis behaviour; a fake would test the fake.
- **Tokens are stored in Redis unencrypted.** Redis is password-protected
  and listens on 127.0.0.1 only; the token lives one hour. Fernet stays
  reserved for user refresh tokens, which live for months.
- **Both settings are required in production**, optional elsewhere, and
  must be set together.

### Commands (PowerShell)

```powershell
# Inside backend/
uv run poe test-up        # test PostgreSQL (55433) and test Redis (56380)
uv run poe test-cov       # all tests + coverage
uv run poe test-unit      # only tests that need neither container
uv run poe test-down      # remove both test containers

uv run pytest -m redis                       # only the Redis tests
uv run pytest tests/test_github_client.py -v # one file, one line per test

# The real GitHub App (needs both settings in .env and the dev Redis)
uv run poe up
uv run poe github-check

# Look at the cached entry: the key name and its remaining lifetime.
# Never print its value.
docker exec codesage_redis redis-cli --scan --pattern "codesage:github:*"
```

### Interview Q&A

**Q: How does a GitHub App authenticate, and why two steps?**
A: The App holds an RSA private key. It signs a short-lived JWT, which
proves its identity to GitHub, and exchanges that for an installation
access token that is valid for one hour and only for the repositories one
account granted. Two steps keep the powerful, long-lived secret (the key)
on our machine: what travels and what is used for real work expires
quickly and is limited to one installation.

**Q: You cache tokens. What must be in the cache key, and what goes wrong
otherwise?**
A: Everything that makes two tokens different: the installation and the
scope, meaning the repositories and permissions the token was limited to.
If the scope were missing, a job that asked for a read-only token for one
repository could receive a cached token with write access to all of them.
I hash a canonical form of the scope into the key, and I verify the stored
scope again on every read, so even a wrongly placed entry is never
returned.

**Q: How do you keep credentials out of logs and error messages?**
A: At three levels. The types refuse to show them: the key object has a
fixed `repr` and tokens are `SecretStr`. Errors are our own classes with
fixed messages, raised without a link to the HTTP library's exception,
because that one holds the request with its `Authorization` header. And a
test records every log line of a full run, including failures, and asserts
that neither the token, the JWT nor the key appears.

### Gotchas

- GitHub wants `Authorization: Bearer <jwt>` for a JWT. The older `token`
  scheme is for other credentials.
- `exp` more than ten minutes ahead is rejected with 401, and so is a
  clock that is off by more than a minute. A 401 here usually means: wrong
  client ID, wrong key or wrong clock.
- An empty list of repositories in the request body would mean "no
  restriction" to GitHub. `TokenScope` refuses empty restrictions.
- `raise NewError(...)` inside an `except` block silently attaches the
  original exception as `__context__`. `from None` hides it from the
  traceback but it is still referenced. Raising after the block avoids it.
- `KEYS pattern` blocks Redis while it scans everything; `SCAN` does not.
- A key pattern `...:12*` also matches installation 123. The separator
  after the id (`...:12:*`) prevents that.
- redis-py uses one method signature for its sync and async clients, so
  mypy sees "a value or an awaitable". A small helper awaits when needed.
- The pre-commit hooks flagged a fake PEM header inside a test. The test
  now builds its damaged key from the throwaway key at run time, so no
  key-shaped text is in the repository.
- A log field named `token` is blanked by the logging redactor from
  Phase 0.3. That is a second safety net, not a reason to log one.
- Creating symbolic links on Windows needs Developer Mode or administrator
  rights; the two symlink tests skip themselves without it.
- File permission bits mean little on Windows, so the "readable by others"
  warning exists on Linux and macOS only (and is tested in CI).
- githubkit 0.18 prints a deprecation warning about `httpx`. It works; a
  switch to its new HTTP library would be a new dependency and a decision.
- After a Docker Desktop restart the engine can take a long time to answer
  and every `docker` command hangs meanwhile. Wait for `docker ps` to
  answer before starting the test containers.

## 2026-12-23 - Phase 1.2: webhook endpoint, signature, dedupe, queue

### Built

The door GitHub knocks on, and the queue behind it.

- **`POST /webhooks/github`**: reads the body with a size limit, verifies
  GitHub's signature on the raw bytes, recognises duplicates, stores the
  payload, queues a job and answers `202 Accepted`.
- **Signature check**: HMAC-SHA256 with a shared secret, compared in
  constant time, before anything is parsed.
- **Delivery store** (Redis): remembers accepted delivery ids for 3 days and
  holds a queued payload for at most a day.
- **Job queue** (arq): the API puts a job into Redis; a separate worker
  process takes it out and runs it. Jobs carry ids only.
- **Worker**: `uv run poe worker`. No handlers exist yet, so every job ends
  as `no_handler`; Phase 1.3 adds them.
- **`uv run poe webhook-check`**: eight synthetic requests, built and signed
  on this machine, that check every answer of the endpoint.

Result of the checks: ruff clean, mypy --strict clean (70 files),
**658 tests pass** (176 more than after 1.1; 2 POSIX-only tests run in CI),
measured coverage **97.47%** (1292 statements, 26 missed; 252 branches),
all hooks pass. A mutation check broke 30 rules on purpose; the tests
caught 28 at first, one test was tightened and the other break is stopped
by the log redactor. The real server and worker were run with dummy
settings against the test Redis. Manually verified: all eight checks pass
and the worker finishes the synthetic delivery.

Real deliveries from GitHub are still switched off: the App's webhook is
inactive, because GitHub needs a public URL.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/github/webhook_signature.py` | `compute_signature` and `verify_signature` (HMAC-SHA256, `hmac.compare_digest`). |
| `backend/src/app/github/webhook_events.py` | Header names, shape checks for delivery id and event name, the list of handled events, `WebhookEnvelope`. |
| `backend/src/app/github/webhook_deliveries.py` | `WebhookDeliveryStore`: claim, confirm, release, store / load / delete payload. |
| `backend/src/app/services/webhooks.py` | `WebhookService.receive`: the seven steps in their fixed order. |
| `backend/src/app/api/body.py` | `read_limited_body`: counts while it reads. |
| `backend/src/app/api/routes/webhooks.py` | The route. Moves bytes and headers to the service, nothing else. |
| `backend/src/app/jobs/__init__.py` | Layer rule for background jobs. |
| `backend/src/app/jobs/queue.py` | `JobQueue.enqueue_webhook`, JSON job format, arq connection settings. |
| `backend/src/app/jobs/webhooks.py` | `process_github_webhook`: the job, and the (still empty) handler table. |
| `backend/src/app/jobs/worker.py` | `build_worker` and the worker entry point. |
| `backend/src/app/github/webhook_check.py` | The synthetic check command. |
| `backend/src/app/core/config.py` | `GITHUB_WEBHOOK_SECRET`, `WEBHOOK_MAX_BODY_BYTES`. |
| `backend/src/app/core/errors.py` | New errors for 400, 401 and 413. |
| `backend/src/app/main.py`, `api/deps.py` | Create the job queue at startup, build the service per request. |
| `backend/tests/support/webhooks.py` | Signing helper, sample payload, in-memory fakes. |
| `backend/tests/test_webhook_signature.py` | 51 tests: signature, header shapes, envelope. |
| `backend/tests/test_webhook_service.py` | 37 tests: order of the steps and every outcome, with fakes. |
| `backend/tests/test_webhook_api.py` | 29 tests: status codes, body limit, settings. |
| `backend/tests/test_webhook_deliveries.py` | 14 tests against the real test Redis. |
| `backend/tests/test_webhook_flow.py` | 15 tests: API, Redis, arq and worker together. |
| `backend/tests/test_webhook_setup.py` | 27 tests: job format, worker, check command, layer guards. |
| `backend/pyproject.toml`, `uv.lock` | arq 0.28.0, redis-py pinned to 5.x, poe tasks `worker` and `webhook-check`. |
| `README.md`, `.env.example` | Document the endpoint, the two settings and the known limits. |

### How it works

```text
GitHub ── POST /webhooks/github ──▶ route ──▶ WebhookService.receive
  1. read the body, at most 1 MiB                         413
  2. HMAC-SHA256(secret, raw body) == X-Hub-Signature-256  401
  3. delivery id and event name have a sane shape          400
  4. ping -> "pong", unhandled event -> "ignored"          202
  5. parse the JSON                                        400
  6. claim the delivery id in Redis
        already queued   -> "duplicate"                    202
        claimed by another request right now               503
  7. store the payload, queue the job, confirm the claim
        anything fails   -> give the claim back            503
     "accepted"                                            202

worker ── takes the job ──▶ process_github_webhook(envelope)
  load the payload, run the handler for the event, delete the payload
```

**Why the raw body.** GitHub computes the signature over the exact bytes
it sends. Parsing JSON and writing it out again keeps the meaning but
changes bytes (spaces, key order), so the check must run on what arrived,
and before a parser touches data from an unknown sender.

**The claim, in two steps.** `SET key "pending" NX EX 60` succeeds for
exactly one request (`NX` = only if the key does not exist). After the job
is queued the value becomes `"queued"` with a 3-day expiry. If the process
dies in between, the pending mark disappears after 60 seconds and GitHub's
redelivery is accepted. If storing or queueing fails, the service deletes
the claim itself and answers 503.

**Why the payload is not in the job.** arq logs the arguments of every job
it starts. So a job carries only the envelope (delivery id, event, action,
installation id, repository id) and fetches the payload from its own Redis
key, which is deleted when the job has dealt with it.

**The size limit.** The body arrives in chunks. `read_limited_body` first
looks at `Content-Length` (refuse without reading), then counts every
chunk and stops as soon as the limit is passed, because the header can be
missing or wrong.

**Two processes.** The API answers within milliseconds; the worker does
the slow part. They share nothing but Redis, so either can be restarted
alone.

### Key concepts

- **Webhook**: the other side calls us when something happens, instead of
  us asking repeatedly.
- **HMAC**: a hash that includes a secret key. It proves two things at
  once: who sent the message and that it was not changed.
- **Constant-time comparison**: takes the same time wherever the first
  difference is, so response times reveal nothing about the right value.
- **Idempotency key**: an id (here `X-GitHub-Delivery`) that lets a
  receiver recognise "I have seen this one".
- **`SET NX EX`**: set only if absent, with an expiry. One atomic command
  that works as a lock.
- **202 Accepted**: "received and queued", as opposed to 200 "done".
- **Job queue and worker**: producer and consumer decoupled by a queue.
- **At-least-once delivery**: a job may run twice (after a crash), never
  zero times silently. Handlers must therefore be safe to repeat.
- **Burst mode**: the worker runs what is queued and stops; used in tests.
- **Serialisation format as a security decision**: loading a pickle runs
  code, loading JSON does not.
- **Streaming a request body**: reading it piece by piece instead of all
  at once.

### Decisions

- **Queue the work, do not do it in the request.** Rejected: handling the
  event inside the request. GitHub ends the connection after 10 seconds and
  does not retry failed deliveries by itself, so a slow or crashing handler
  would lose events.
- **arq 0.28.0 with redis-py pinned to 5.x.** arq requires `redis<6`. Left
  alone, the resolver would have kept redis-py 8 and silently picked a
  three-year-old arq. The whole existing suite was run again after the
  change (482 passed).
- **Payload beside the job, not inside it**, because the queue library
  logs job arguments.
- **JSON instead of pickle** for jobs.
- **Two-step claim with a 60-second pending state**, so no crash can make
  a delivery "seen" without a job.
- **A request that meets a pending claim gets 503, not 202.** A 202 would
  promise a job that may never exist.
- **A failing handler releases the delivery**, so redelivering from GitHub
  works. The job logs the exception type only: an exception message may
  quote the payload.
- **Only four events are queued** (`installation`,
  `installation_repositories`, `github_app_authorization`, `pull_request`).
  Everything else is acknowledged without being parsed or stored.
- **Results are not kept** in Redis (`keep_result=0`).
- **The endpoint has no version prefix**: its URL is registered at GitHub
  and must not move.
- **No tunnel.** Local verification uses synthetic signed requests; real
  deliveries wait for a public URL.

### Known limits until Phase 1.4

Phase 1.4 records deliveries in PostgreSQL. Until then:

- Accepted deliveries are remembered in Redis only. If Redis loses its
  data, a redelivery of a processed event is accepted again.
- A worker that dies in the middle of a job makes arq run the job again.
- A job that does not start within a day is dropped by the queue, while
  its delivery still counts as a duplicate for 3 days. Only the log shows
  it.
- GitHub does not sign the delivery id header. A captured, validly signed
  body replayed with a new id is accepted as a new delivery.
- If a crash happens after the job was queued and before the claim was
  confirmed, and the job has already finished when GitHub redelivers, the
  event is processed a second time.

### Commands (PowerShell)

```powershell
# Inside backend/. First set GITHUB_WEBHOOK_SECRET in .env.
uv run poe up              # PostgreSQL and Redis
uv run poe dev             # terminal 1: the API
uv run poe webhook-check   # terminal 2: eight synthetic requests
uv run poe worker          # terminal 2: run queued jobs; Ctrl+C to stop

uv run pytest tests/test_webhook_service.py -v   # no Redis needed
uv run pytest tests/test_webhook_flow.py -v      # needs poe test-up
```

### Interview Q&A

**Q: How do you know a webhook request really comes from GitHub?**
A: GitHub and my service share a secret. GitHub sends an HMAC-SHA256 of
the request body, computed with that secret, in a header. I compute the
same HMAC over the raw bytes I received and compare the two in constant
time. Without the secret nobody can produce a matching value, and any
change to the body changes it. I do this before parsing, and without a
configured secret the endpoint refuses everything.

**Q: GitHub may deliver the same event twice. How do you handle that, and
what can still go wrong?**
A: Every delivery has an id. I claim it in Redis with `SET NX`, which only
one request can win, and answer "duplicate" for an id I already queued.
The hard part is the moment between claiming and queueing: a crash there
must not mark an event as handled. So the claim starts as "pending" with a
60-second expiry and only becomes permanent once the job exists; on a
failure I delete it and answer 503. What remains is at-least-once
processing: in rare crash cases an event can run twice, so handlers must
be idempotent. Durable tracking in PostgreSQL closes most of that.

**Q: Why answer 202 and use a queue instead of doing the work directly?**
A: GitHub waits 10 seconds at most and does not retry on its own. The work
behind an event, later a whole code review, takes much longer and can
fail. So the request only verifies, records and queues, which takes
milliseconds, and a separate worker does the rest. That also isolates
failures: a crashing job cannot take the API down, and the worker can be
restarted or scaled without touching it.

### Gotchas

- The dependency resolver solved the arq / redis-py conflict by picking a
  very old arq without saying so. Check which version was installed, not
  only that the install succeeded.
- arq logs job arguments at INFO. Whatever is in a job is in the log.
- arq's default job format is pickle.
- structlog's first argument is called `event`, so a log field named
  `event` crashes the log call. The GitHub event is logged as
  `github_event`.
- A pydantic validation error prints the rejected input unless the model
  sets `hide_input_in_errors`.
- `raise` inside `except` attaches the original exception. Errors that
  must carry nothing are raised after the block.
- arq cannot install signal handlers on Windows; Ctrl+C arrives as
  `KeyboardInterrupt` instead. With `handle_signals=False` its shutdown
  uses a Unix-only signal and fails on Windows, so the default is kept.
- A FastAPI route with a body parameter parses JSON before the function
  runs. The webhook route has none and reads the stream itself.
- `Content-Length` can be absent (chunked upload) or wrong; a limit must
  count the bytes that actually arrive.
- redis-py 5 has an incorrect type hint for `config_get` with several
  names; the test helpers ask for one name per call.
- A test that compares a value to the constant it came from proves
  nothing about the constant. The mutation check found one.
- GitHub sends form-encoded bodies if the webhook's content type is set
  wrongly at GitHub. Here that is a 400; the App must use
  `application/json`.

## 2026-12-23 - Phase 1.3: installations, repositories, first migration

### Built

CodeSage now remembers where the App is installed and which repositories
it may see.

- **Two tables**, `installations` and `repositories`, created by the first
  Alembic migration (`0001`).
- **Handlers** in the worker for three GitHub events: `installation`,
  `installation_repositories` and `github_app_authorization` (the last one
  only writes a log line until users exist in Phase 2).
- **Event clocks**, so duplicates, late events and events in the wrong
  order cannot give access back that was taken away.
- **`uv run poe installation-check`**: plays one made-up installation
  through ten steps (API, Redis, worker, PostgreSQL), checks the database
  after each step and deletes its own records.
- **`uv run poe db-upgrade`** and **`db-current`** for migrations.

Order changed against the original plan: the two tables moved from 1.4
into this step, because the handlers need somewhere to write. `PLAN.md`
says so. Phase 1.4 keeps `webhook_deliveries` and durable delivery
tracking.

Result of the checks: ruff clean, mypy --strict clean (92 files),
**845 tests pass** (187 more than after 1.2; 2 POSIX-only tests run in CI),
measured coverage **98.67%** (1913 statements, 16 missed; 350 branches),
all hooks pass. A mutation check broke 48 rules on purpose: 47 were caught
at first, one test was added for the last. The real API and worker were run
as processes with dummy settings against the test containers. Manually
verified: migration `0001` applied to the development database, all ten
installation checks and all eight webhook checks pass.

Real deliveries from GitHub are still switched off.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/models/base.py` | `Base` and fixed names for constraints and indexes. |
| `backend/src/app/models/installation.py` | `Installation` table model. |
| `backend/src/app/models/repository.py` | `Repository` table model with the two switches. |
| `backend/alembic.ini` | Alembic configuration. Holds no database address. |
| `backend/src/app/migrations/env.py` | Connects migrations to the database from the app settings. |
| `backend/src/app/migrations/versions/0001_installations_repositories.py` | The first migration, written by hand. |
| `backend/src/app/repositories/context.py` | `SystemContext`: "the system is acting, for this reason". |
| `backend/src/app/repositories/installations.py` | All SQL for the two tables: lock, upsert with the clock rule, cleanup. |
| `backend/src/app/github/webhook_payloads.py` | Pydantic models for the parts of the payloads that are read. |
| `backend/src/app/services/installations.py` | `InstallationSyncService`: one method per event, one transaction each. |
| `backend/src/app/services/synthetic.py` | Ids of the made-up installation, its state and its cleanup. |
| `backend/src/app/cli/installation_check.py` | The check command. |
| `backend/src/app/core/clock.py` | `utc_now` and the `Clock` type, shared. |
| `backend/src/app/core/database.py` | `create_session_factory`. |
| `backend/src/app/jobs/webhooks.py`, `worker.py` | Handler table; worker startup builds the service, shutdown closes the database. |
| `backend/src/app/github/webhook_events.py`, `webhook_deliveries.py`, `services/webhooks.py` | The time of first arrival travels with every job. |
| `backend/tests/support/database.py`, `conftest.py` | Rebuild the test schema from the migrations; session fixtures. |
| `backend/tests/support/installations.py` | Synthetic payloads, envelopes, a recording token cache. |
| `backend/tests/test_installation_sync.py` | 74 tests: every rule, against real PostgreSQL. |
| `backend/tests/test_installation_store.py` | 20 tests: contexts, database constraints, lock, cleanup. |
| `backend/tests/test_installation_flow.py` | 32 tests: request to database, and the check command. |
| `backend/tests/test_installation_payloads.py` | 11 tests: payload models and the clock. |
| `backend/tests/test_installation_setup.py` | 19 tests: layer, switch and log guards. |
| `backend/tests/test_migrations.py` | 12 tests: up, down, models match, rebuild. |
| `backend/pyproject.toml`, `uv.lock` | alembic; poe tasks; coverage settings. |
| `README.md`, `PLAN.md` | Migrations, the rules, the check; the changed order. |

### How it works

```text
worker: process_github_webhook(envelope)
   |  payload from Redis
   v
InstallationSyncService.on_installation / on_installation_repositories
   1. action known?            no  -> "ignored_action", nothing read
   2. payload valid?           no  -> "invalid_payload", nothing stored
   3. BEGIN
        INSERT installation ... ON CONFLICT DO NOTHING
        SELECT ... FOR UPDATE          (one job per installation at a time)
        uninstalled already?           -> nothing changes ("uninstalled")
        apply the event, guarded by its clock
      COMMIT                           (or ROLLBACK: nothing of the event)
   4. drop the installation's cached GitHub tokens, if the event calls for it
```

**The clock.** GitHub does not promise an order, a failed delivery can be
redelivered hours later, and four jobs run at once. So every change that
gives or takes access carries a clock with two parts, compared left to
right:

1. `installation.updated_at` from the payload: GitHub's own time.
2. The time the delivery id first reached CodeSage. A redelivery keeps it.

A row stores the clock of the last change applied to it and only moves
forward. Access is **given** only by a strictly newer clock. Access is
**taken** by a newer clock, or by an equal one while the row is still
active: a tie goes to the removal.

**Uninstalled is final.** GitHub gives a re-installation a new id. A row
with `uninstalled_at` therefore never changes again, whatever arrives.

**Marker rows.** A removal of a repository that was never seen still
inserts a row, marked removed. Without it, an older "added" arriving later
would create the repository as active.

**The upsert.** Repositories are written with one statement,
`INSERT ... ON CONFLICT (github_repository_id) DO UPDATE ... WHERE <clock
rule>`. Insert, comparison and update happen inside PostgreSQL in one step,
so no other job can slip in between "read the clock" and "write".

**The switches.** `reviews_enabled` and `sandbox_approved` default to
`false` in the model and in the database. No event sets either to `true`.
A repository that is removed, uninstalled or moved to another installation
gets both set back to `false` (approved by me), and a CHECK constraint
makes "removed and still switched on" impossible to store.

**Cached tokens** are dropped after the commit, for duplicates as well. If
dropping fails, the job fails and the delivery can be redelivered; the
second run finds the state stored and clears the cache.

### Key concepts

- **ORM model**: a Python class that describes one table.
- **Migration**: a numbered script that changes the schema. The schema's
  history lives in version control and every database reaches the same
  state by running the same scripts.
- **Upsert**: insert, or update if the row exists, as one statement.
- **Row lock (`SELECT ... FOR UPDATE`)**: other transactions that want the
  same row wait until this one ends.
- **Transaction**: all or nothing. `session.begin()` commits at the end of
  the block and rolls back if an exception leaves it.
- **Idempotent**: doing it twice gives the same result as doing it once.
- **Soft delete / tombstone**: a row is marked instead of removed, so the
  fact "this was taken away" survives.
- **Logical clock / version**: a value that only grows; a change is applied
  only if its version is newer than the stored one.
- **Fail closed**: when in doubt, the answer is "no access".
- **Server default**: a default the database applies itself, whatever
  program writes the row.
- **CHECK constraint**: a rule the database enforces on every row.
- **Naming convention**: fixed names for constraints, so a later migration
  can refer to them.
- **Savepoint**: a nested transaction; the tests use it to undo everything
  a test wrote.

### Decisions

- **Mark, do not delete.** Rejected: deleting rows on uninstall and
  removal. Later phases hang consent, runs and audit entries on these rows,
  and a deleted row cannot refuse a late "added" event.
- **Tables moved from 1.4 into 1.3**, so the handlers are verifiable end
  to end.
- **Our own `id` as primary key**, GitHub's id in a unique column. Other
  tables point at ours.
- **Two-part clock** instead of trusting the order of processing. I could
  not confirm from real deliveries whether `installation.updated_at`
  changes on every event; if it does not, the arrival time decides.
- **Switches are reset on removal and on a move** (approved). Coming back
  is not consent.
- **Tokens are dropped on "added" too** and on duplicates: dropping a
  cache entry is always safe.
- **An unusable payload is not a failed job.** Redelivering the same bytes
  cannot help, so it is logged by field name and not released.
- **Migrations live inside the package** (`src/app/migrations`), because
  the production image copies `src/` only.
- **The migration is written by hand**, and a test compares its result
  with the models.
- **No task undoes a migration.** A downgrade drops data and is typed by
  hand.
- **`github_app_authorization` only logs** until users and sessions exist.
- **The check uses nineteen-digit ids** and deletes only rows that match
  them and the account name `codesage-synthetic`.
- **The test schema is rebuilt at the start of every test run.** The
  mutation check showed that a kept schema hides an edited migration.

### Known limits

- If Redis loses its data, the arrival time of older deliveries is gone
  (Phase 1.4 moves it to PostgreSQL). Together with equal GitHub
  timestamps, a replayed old "added" could then restore a removed
  repository.
- `repository` events (rename, visibility, deletion) are not handled, so a
  stored name or `private` flag can be out of date.
- A `created` payload above the body limit (1 MiB) is refused with 413.
- The worker needs a migrated database; without the tables every job fails
  and its delivery is released.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe up                   # PostgreSQL and Redis
uv run poe db-upgrade           # apply pending migrations (development database)
uv run poe db-current           # which migration is the database at
uv run poe dev                  # terminal 1: the API
uv run poe worker               # terminal 2: the worker
uv run poe installation-check   # terminal 3: ten steps, then cleanup

uv run pytest tests/test_installation_sync.py -v   # needs poe test-up
```

### Interview Q&A

**Q: Webhooks can arrive twice, late or in the wrong order. How do you keep
your data correct?**
A: I do not rely on the order of arrival. Every change carries a version:
GitHub's own timestamp of the installation and, as a tie-breaker, the time
the delivery first reached me, which a redelivery keeps. Each row stores
the version of the last change applied and only accepts a newer one, and
that comparison is part of the SQL statement that writes, so it is atomic.
A duplicate is "not newer" and changes nothing. Giving access needs a
strictly newer version; on a tie the removal wins. And an uninstall is
final, because GitHub issues a new id for a re-install.

**Q: Why a migration tool instead of creating the tables from the models?**
A: Creating tables from models only works on an empty database. A real
database has data, so every schema change must be a step from the previous
state: add this column, fill it, add this constraint. Migrations are those
steps, numbered and in version control, so development, CI and production
all reach the same schema the same way. I write them by hand and a test
compares the migrated database with the models, so the two cannot drift.

**Q: What does "one transaction per event" protect against?**
A: Half-applied events. An install event writes an installation and many
repositories; if the process dies in the middle, a partial write would
leave an installation without its repositories. Inside one transaction
either all of it is committed or none. I also lock the installation's row
first, so two jobs for the same installation run one after the other. The
cache in Redis cannot be part of that transaction, so it is cleared after
the commit, and that step is safe to repeat.

### Gotchas

- SQLAlchemy's async engine runs its synchronous parts in greenlets, and
  Alembic loads migration scripts under a module name of its own. Coverage
  needed both `concurrency = ["greenlet", "thread"]` and a `source` path,
  or it reported code that ran as never executed.
- `alembic.config.Config` binds `sys.stdout` when the module is imported.
  To capture what a command prints, pass `stdout=` explicitly.
- Alembic's `env.py` starts its own event loop. Inside async code it must
  be handed a connection (`config.attributes["connection"]`) or run in a
  thread.
- Alembic's comparison of models and database does not look at CHECK
  constraints; those need tests of their own.
- A long-lived test database keeps its schema. Editing a migration then
  changes nothing until the schema is rebuilt.
- `onupdate` on a column is not applied by `INSERT ... ON CONFLICT DO
  UPDATE`; the upsert sets `updated_at` itself.
- `(a, b) < (c, d)` compares left to right in PostgreSQL, exactly like a
  tuple in Python. SQLAlchemy writes it with `tuple_()`.
- GitHub sends `updated_at` as text with an offset in newer payloads and
  as a number of seconds in older ones. `AwareDatetime` accepts both and
  refuses a time without a zone.
- A log field whose name contains "token" is blanked by the redactor, even
  if it is a count. The count of dropped cache entries is called
  `cache_entries_dropped`.
- A burst worker waits one poll interval (0.5 s) before it stops; tests
  that start many workers shorten it.
- Ids with nineteen digits fit a BIGINT and Python, but not a JavaScript
  number. They are only used by the local check.

## 2026-12-23 - Phase 1.4: durable webhook deliveries in PostgreSQL

### Built

A webhook delivery is now a row in PostgreSQL. Redis only holds a pointer
to it. Losing Redis, the worker or both no longer loses a delivery.

- **Table `webhook_deliveries`** (migration `0002`): one row per delivery
  id with its status (`queued`, `processed`, `dead`), attempt count, the
  payload while it waits, and a SHA-256 fingerprint of the payload.
- **Intake in the API**: one transaction decides what an arrival is: new,
  duplicate, conflict (same id, other content: HTTP 409) or a redelivery of
  a delivery that was given up. The answer is 202 as soon as the row is
  committed, also when Redis is down.
- **Processing in the worker**: each attempt is two transactions. The
  handler's changes and the mark "processed" are one commit.
- **Retries**: at most 5 attempts, waits of 30 s, 2 min, 10 min, 1 h, then
  `dead`.
- **Recovery sweep**: an arq cron job at worker start and every minute. It
  gives up expired or exhausted deliveries, deletes finished rows after 30
  days and queues every delivery that is due.
- **Payload limits**: a payload exists only while its delivery is `queued`
  (a database constraint), at most 24 hours.
- **`uv run poe deliveries`**: a read-only report with ids, status and
  attempts. It never reads a payload.
- **Token cache epoch**: a token that was requested from GitHub before an
  invalidation can no longer be stored after it.

Changed against the plan and against earlier steps:

- The token cache from Phase 1.1 got an invalidation counter per
  installation (see "How it works"). This closes a race found while
  testing cache invalidation.
- A reused delivery id with other content is answered with 409, not as a
  duplicate.
- Installation handlers no longer open their own transaction and drop the
  cached tokens inside the delivery's transaction, before the commit
  (Phase 1.3 dropped them after it).
- arq's own retry is switched off (`max_tries=1`). PostgreSQL decides
  about retries.
- The Redis delivery store from Phase 1.2 and its tests are removed.
- `installation-check` also deletes the delivery rows that name its
  synthetic installation.

Result of the checks: ruff clean, mypy --strict clean (100 files),
**936 tests pass** (91 more than after 1.3; 2 POSIX-only tests run in CI),
measured coverage **98.78%** (2231 statements, 17 missed; 396 branches),
all hooks pass. A mutation check broke 50 rules on purpose: 48 were caught
at first, one test was added for the 49th, and the 50th cannot be told
apart because a database constraint enforces the same rule. The real API
and worker were run as processes with dummy settings against the test
containers, including "stop the worker, send a delivery, empty Redis,
start the worker". Manually verified: migration `0002` applied to the
development database, installation checks and webhook checks pass, a
delivery sent while the worker was stopped is processed after the restart,
and processed deliveries hold no payload.

Real deliveries from GitHub are still switched off.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/models/webhook_delivery.py` | `WebhookDelivery` model and `DeliveryStatus`. |
| `backend/src/app/migrations/versions/0002_webhook_deliveries.py` | Table, six CHECK constraints, partial index. Written by hand. |
| `backend/src/app/repositories/webhook_deliveries.py` | All SQL: insert-or-lock, lock a due delivery, lock an attempt, overdue rows, due ids, purge, report, cleanup. |
| `backend/src/app/services/webhook_deliveries.py` | The rules as constants, `DeliveryIntake.record`, `give_up`, the report. |
| `backend/src/app/services/webhook_processing.py` | `WebhookProcessor`: `process` (one attempt) and `recover` (the sweep). |
| `backend/src/app/services/webhooks.py` | Intake order in the API; 503, 409, 202. |
| `backend/src/app/services/installations.py` | Handlers work in the caller's transaction; tokens dropped before the commit. |
| `backend/src/app/jobs/queue.py`, `webhooks.py`, `worker.py` | A job carries the delivery id only; the cron job; `max_tries=1`. |
| `backend/src/app/github/token_cache.py`, `app_auth.py` | The invalidation epoch and the conditional store (Lua script). |
| `backend/src/app/cli/deliveries.py` | The report command. |
| `backend/src/app/cli/installation_check.py`, `services/synthetic.py` | The check waits on the delivery's status in PostgreSQL and cleans up its delivery rows. |
| `backend/src/app/api/deps.py`, `main.py` | One session factory on `app.state`. |
| `backend/tests/support/deliveries.py` | A movable clock, helpers to record and change deliveries, a burst worker. |
| `backend/tests/test_webhook_deliveries.py` | 43 tests: intake, concurrency, queries, database constraints. |
| `backend/tests/test_webhook_processing.py` | 35 tests: attempts, retries, fencing, crash, sweep, expiry, cache order. |
| `backend/tests/test_webhook_flow.py` | 21 tests: request to database through real Redis and a real worker. |
| `backend/tests/test_deliveries_cli.py` | 8 tests: the report. |
| `backend/tests/test_github_token_cache.py`, `test_github_app_auth.py` | Epoch and race tests. |
| `backend/tests/test_installation_*.py`, `test_migrations.py`, `test_webhook_service.py`, `test_webhook_api.py`, `test_webhook_setup.py` | Adapted to the new transaction owner, the second migration and the new intake. |
| `backend/pyproject.toml`, `README.md` | The `deliveries` task; the webhook section rewritten. |

Removed: `backend/src/app/github/webhook_deliveries.py` (the Redis store).

### How it works

```text
GitHub --POST--> API                                     worker
                  1. size limit, signature (401)
                  2. headers, ping / unhandled -> 202
                  3. BEGIN
                       INSERT ... ON CONFLICT DO NOTHING
                       SELECT ... FOR UPDATE
                       new? duplicate? conflict? dead?
                     COMMIT            (failure -> 503)
                  4. enqueue(delivery id)   --Redis-->   process(delivery id)
                     (failure -> still 202)               A. BEGIN  lock if due
                                                             attempts += 1
                                                             next_attempt_at = later
                                                           COMMIT
                                                          B. BEGIN  lock (id, attempt)
                                                             run handler
                                                             status = processed
                                                             payload = NULL
                                                           COMMIT
                      every minute and at start:  sweep --> give up, purge, enqueue due
```

**Who decides what an arrival is.** The delivery id has a UNIQUE
constraint. `INSERT ... ON CONFLICT DO NOTHING` lets exactly one of two
simultaneous requests insert; the other waits, inserts nothing, and then
reads the row. Both then lock the row with `FOR UPDATE`, so the decision
is made by one request at a time:

| Stored row | Arrival | Result |
|---|---|---|
| none | any | row inserted, `202 accepted` |
| `queued` or `processed`, same fingerprint and event | same | `202 duplicate`, nothing changes |
| any, other fingerprint or event | other content | `409`, `conflict_count + 1`, row unchanged |
| `dead`, same fingerprint | redelivery | queued again, attempts 0, `received_at` kept |

`received_at` is kept on purpose: it is part of the event clock from
Phase 1.3, so a redelivered event keeps its place in time.

**Why two transactions per attempt.** The attempt must be counted even if
the worker dies inside the handler, otherwise a delivery that crashes the
worker would be retried forever. So step A commits the count before the
handler starts. Step A also moves `next_attempt_at` into the future. That
one field does two jobs:

- A second job for the same delivery finds it "not due" and starts
  nothing, so it uses up no attempt.
- If the worker dies, nobody has to notice. The row is still `queued`, and
  when the time passes it is simply due again.

Step B runs the handler and marks the delivery in the same transaction.
There is no moment where the handler's changes are committed but the
delivery still counts as unprocessed, or the other way round.

**The attempt number as a fencing token.** Step B locks the row with
`WHERE id = ... AND status = 'queued' AND attempts = <my attempt>`. If the
job was so slow that a newer attempt has started, the number no longer
matches and the old job gets no row. It cannot overwrite the newer result.

**`FOR UPDATE SKIP LOCKED`.** A row locked by another transaction is
skipped instead of waited for. Several workers and the sweep can look at
the same rows without queuing up behind each other.

**Failure.** If the handler raises, the transaction of step B is rolled
back, and a third small transaction stores the class name of the
exception. After attempt 5 it marks the delivery `dead` and removes the
payload. The message of the exception is never stored or logged: it could
quote the payload. A cancelled job (worker shutting down) writes nothing.

**The sweep.** In one transaction it

1. gives up rows that are expired (`dead`, result `expired`) or out of
   attempts with the last attempt's grace time over
   (`attempts_exhausted`),
2. deletes finished rows older than 30 days,
3. reads the ids that are due.

Then it enqueues those ids. arq refuses a job whose id is already queued,
so sweeping twice does no harm. The sweep is what repairs every gap: a
failed enqueue, an emptied Redis, a crashed worker, a retry that is due.

**Constraints as a second line.** The rules "a payload exists only while
queued", "a due time exists only while queued" and "a finished time exists
unless queued" are CHECK constraints. Code that forgets to remove a
payload cannot commit.

**The partial index.** `ix_webhook_deliveries_due` covers
`next_attempt_at` only for rows `WHERE status = 'queued'`. The sweep's
query needs only waiting rows, so the index stays small however many
finished rows exist.

**Tokens and the transaction.** When an installation is suspended,
uninstalled or changed, its cached GitHub tokens must go. The handler now
flushes its changes to the database, then deletes the cache entries, and
only then the transaction commits. If Redis cannot be reached, the event
is rolled back and retried. Dropping a moment early is harmless, because
GitHub has already made the change on its side.

**The epoch.** One race was left: caller X asks GitHub for a token, the
webhook worker empties the cache, then X stores its (now outdated) token.
Each installation therefore has a counter in Redis.

```text
X: epoch = 7            (read before asking GitHub)
X: ask GitHub ...
worker: INCR epoch -> 8, delete cached tokens
X: store token IF epoch is still 7   -> refused; X still gets its answer
```

The "compare and store" is a small Lua script, because Redis runs a script
as one step and nothing can happen between the comparison and the SET.

### Key concepts

- **Transactional inbox**: record a message in the same database as your
  data before acknowledging it, and process it from there. The queue
  becomes a hint, the database the truth.
- **At-least-once delivery + idempotent processing = effectively once.**
  A delivery may be tried several times; the status row and the event
  clocks make a repeat harmless.
- **Lease by timestamp**: "not due before time T" works as a lock that
  releases itself if its holder dies. No heartbeat, no cleanup of locks.
- **Fencing token**: a number that grows with every attempt, checked when
  writing, so an overtaken worker cannot write.
- **`SKIP LOCKED`**: the standard way to use a table as a work queue in
  PostgreSQL.
- **Poison message**: a message that fails every time. It needs a limit
  and a place to end up (`dead`), or it blocks the system forever.
- **Fingerprint**: a hash of the content, stored instead of the content,
  to compare later without keeping the data.
- **Partial index**: an index over a subset of rows.
- **Atomic script in Redis**: several commands that run as one.

### Decisions

- **PostgreSQL is the source of truth, Redis a pointer.** The alternative
  was to make Redis durable (AOF persistence) and keep the Phase 1.2
  design. Rejected: it still leaves two stores that must agree, the
  handler's database commit and the Redis record could not be one
  transaction, and a status history would still be missing.
- **The payload is stored, for at most 24 hours.** Without it a delivery
  could not be retried after a crash; only GitHub could redeliver it. The
  price is repository metadata in the database for a short time, so the
  time is limited, enforced by a constraint and the sweep.
- **Attempt counted before the handler runs.** Counting afterwards would
  miss exactly the attempts that kill the worker.
- **Retry rules are constants in code, not settings.** They belong
  together (the last grace time must be longer than the job timeout) and
  a test checks that they fit.
- **409 for a conflicting payload.** GitHub never reuses a delivery id, so
  this is either an attack or a bug. Answering "duplicate" would hide it.
- **The sweep is an arq cron job inside the worker.** No new dependency,
  no extra process, and it runs at startup.
- **Only the class name of an error is stored.**
- **Delivery rows carry ids as labels, not foreign keys.** A delivery is
  recorded before any handler has created the installation it is about.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe up
uv run poe db-upgrade     # Running upgrade 0001 -> 0002
uv run poe db-current     # 0002 (head)
uv run poe dev            # terminal 1: the API
uv run poe worker         # terminal 2: the worker (sweeps at start and every minute)
uv run poe webhook-check  # terminal 3
uv run poe deliveries     # counts per status, newest deliveries, no payloads

# Recovery: stop the worker, run webhook-check, look at `deliveries`
# (queued 1, payloads held 1), start the worker, look again.

uv run poe test-up
uv run pytest tests/test_webhook_processing.py -v
uv run poe test-down
```

### Interview Q&A

**Q: Your API puts a job on a queue. What happens if the process dies
between "saved" and "queued", or the queue loses its data?**
A: Nothing is lost, because the queue is not where the work is recorded.
The API first commits the delivery to PostgreSQL and only then tries to
enqueue a job that carries just the id. If that fails, the API still
answers 202. A sweep in the worker asks the database once a minute which
deliveries are due and queues them. So the database is the source of
truth and the queue is only a faster way to hear about new work. This is
the inbox pattern.

**Q: Two workers pick up the same job at the same time. How do you make
sure it runs once and that a retry counter is correct?**
A: Starting an attempt is a short transaction: lock the row if it is
queued and due, increase the attempt number, move the due time into the
future, commit. Only one worker can lock the row; the other one sees a
row that is locked or no longer due and does nothing, so it uses no
attempt. The handler then runs in a second transaction that locks the row
again with the attempt number in the WHERE clause. If a newer attempt has
taken over, the old worker gets no row and cannot write. The handler's
changes and the status "processed" commit together.

**Q: What is a poison message and how do you handle it?**
A: A message that fails every time it is processed, sometimes by crashing
the worker. If the attempt were counted after the handler, a crash would
never be counted and the message would come back forever. I count the
attempt before the handler runs, limit it to five with growing waits, and
then mark the delivery `dead`, remove its payload and log a warning. A
dead delivery stays visible in a report and can be redelivered from
GitHub, which starts it afresh.

### Gotchas

- arq runs cron jobs in burst mode too when `run_at_startup=True`, and a
  burst worker's cron job leaves an `arq:in-progress:...` key behind for a
  short time. Tests that check Redis look at the queue and the job keys,
  not at "no keys at all".
- `async with session.begin():` also commits when the block is left by
  `return`. Only an exception rolls back.
- `asyncio.CancelledError` is not an `Exception`. `except Exception` does
  not catch a cancelled job, which is exactly what is wanted here.
- After waiting for a row lock, PostgreSQL checks the WHERE clause again
  against the new row version. That is why "lock if due" is safe without
  reading first.
- A column with `deferred=True` is not loaded unless asked for
  (`undefer`). The payload is loaded in one function only.
- SQLAlchemy returns the already loaded object when a row is selected
  again in the same session; `populate_existing` refreshes it with what
  the lock query read.
- The app factory configures logging again. A test that captures logs
  must set up its buffer after the app has started.
- arq's Redis connection returns bytes, the API's client returns text.
  The token cache accepts both.
- redis-py's `eval` takes the number of keys, then keys, then arguments,
  all as strings.
- detect-secrets flags a variable whose name contains "SECRET" when it is
  assigned a string. The test marker for leak checks is called
  `LEAK_MARKER`.
- A worker that was started before a code change keeps running the old
  code. Restart the API and the worker after pulling or migrating.

## 2026-12-23 - Phase 1 recap

Phase 1 connected CodeSage to GitHub in both directions. Outward: it can
prove to GitHub that it is the App and get a token for one installation.
Inward: it receives webhooks, checks that they are genuine, records them
durably and keeps two tables in step with what GitHub says. No user, no
review and no OpenAI call exists yet.

### Technologies and why

Each line: what it is, why it was chosen, how it works, what it connects to.

**Talking to GitHub (1.1)**

- **GitHub App**: an identity of its own with fine-grained permissions,
  installed per account. Chosen over a personal access token or an OAuth
  App because access is per installation, short-lived and revocable by the
  repository owner.
- **PyJWT with cryptography (RS256)**: signs a JSON Web Token with the
  App's private key. The token says "I am App X" for 9 minutes, starts 60
  seconds in the past to survive clock drift, and is signed fresh for
  every exchange. GitHub checks the signature with the public key.
- **Private key handling**: the key is a file outside the repository. Its
  path is resolved first and then checked to be outside the repository,
  the file is validated (RSA, at least 2048 bits) and never printed.
- **githubkit**: typed GitHub API client. Exchanges the JWT for an
  installation access token (valid one hour). All GitHub calls live in
  `app/github/`; errors are translated into CodeSage's own error types.
- **Redis as token cache**: a token is reused until 5 minutes before it
  expires, and Redis deletes the entry itself (TTL). The key contains the
  installation id and a fingerprint of the scope (repositories and
  permissions), so tokens with different scopes never share an entry.
  Since 1.4 an invalidation counter per installation stops an outdated
  token from being stored.
- **respx**: fakes HTTP answers in tests, so no test calls GitHub.

**Receiving webhooks (1.2)**

- **HMAC-SHA256** (`hmac`, `hashlib` from the standard library): GitHub
  signs the raw body with a shared secret. CodeSage computes the same
  value over the raw bytes and compares in constant time
  (`hmac.compare_digest`), before any JSON is parsed.
- **Body size limit while reading**: the body is read in chunks and
  refused with 413 as soon as it exceeds the limit, also when the
  `Content-Length` header lies.
- **arq**: a small asyncio job queue on Redis. The API enqueues, a
  separate worker process runs jobs. Jobs are serialized as JSON, not
  pickle, and carry ids only. `app/jobs/` is the only package that
  imports arq.
- **HTTP 202**: "received, will be processed". GitHub waits only a few
  seconds for an answer, so the work happens later in the worker.

**Storing state (1.3, 1.4)**

- **SQLAlchemy 2.0 async with asyncpg**: models as typed classes,
  statements built in Python. Services open the transaction, repository
  functions run the SQL and never commit.
- **Alembic**: numbered migration scripts inside the package
  (`app/migrations`), written by hand. A test migrates an empty database
  and compares it with the models.
- **PostgreSQL features used on purpose**: `INSERT ... ON CONFLICT` for
  insert-or-update in one step, `SELECT ... FOR UPDATE` to serialize work
  on one row, `SKIP LOCKED` for queue-like tables, row-value comparison
  for the event clock, CHECK constraints for rules that must hold whatever
  the code does, a partial index for the sweep.
- **Pydantic models for payloads**: only the fields that are read, strict
  types, errors that do not echo the input.
- **`SystemContext`**: every repository function takes one. It names who
  is acting ("webhook worker", "delivery report") until real users exist
  in Phase 2, and makes "no caller without a reason" checkable by a test.
- **structlog**: every step logs ids, event names, counts and durations.

### Architecture after this phase

```text
                 GitHub
        ^                        |
        | JWT -> token           | webhook (signed)
        |                        v
  app/github/              api/routes/webhooks
  app_jwt, client,               |
  app_auth, token_cache          v
        ^                  services/webhooks  --1. record-->  PostgreSQL
        |                        |                            webhook_deliveries
      Redis                      | 2. enqueue(id)             installations
   (token cache,                 v                            repositories
    arq queue)  <----------  jobs/queue                            ^
        |                                                          |
        +--> jobs/worker --> services/webhook_processing ----------+
                 |                 |  (one transaction: handler + status)
                 |                 v
                 |           services/installations --> repositories/* (SQL)
                 +--> cron: recover (give up, purge, enqueue due)
```

- **Layers**: `api -> services -> repositories -> models`. Routes call no
  GitHub, Redis or SQL directly. `app/github/` knows nothing about the
  database. `app/jobs/` and `app/cli/` are entry points like `app/api/`.
  Guard tests read the imports and fail if a layer reaches the wrong way.
- **Two processes**: the API (uvicorn) and the worker (arq). They share
  PostgreSQL and Redis and nothing else.
- **What lives where**: PostgreSQL holds everything that must survive:
  deliveries, installations, repositories. Redis holds what may be lost:
  job pointers and cached tokens.
- **Commands**: `github-check`, `webhook-check`, `installation-check`,
  `deliveries`, `db-upgrade`, `db-current`, `dev`, `worker`.

Life of one event: GitHub sends `installation_repositories/removed` ->
the API verifies the signature and commits a delivery row -> 202 -> the
worker starts an attempt -> the handler locks the installation, marks the
repository removed if the event's clock allows it, drops the cached tokens
-> the same commit marks the delivery processed and removes its payload.

### Security notes

- **The private key never leaves its file.** Outside the repository, path
  resolved before the check, never logged, never in an error message.
  JWTs live 9 minutes and are never cached or logged.
- **Tokens are short-lived and scoped.** Cached per installation and
  scope, never returned by an API, never logged, dropped when access
  changes, and not stored if an invalidation happened meanwhile.
- **Webhooks are authenticated before they are parsed.** Signature over
  the raw body, constant-time comparison, one error message for "missing"
  and "wrong", size limit while reading, 503 when no secret is set.
- **Replays and duplicates are harmless.** Unique delivery id, payload
  fingerprint, 409 for a reused id with other content, event clocks so a
  late or replayed event cannot give access back. Known limit: GitHub does
  not sign the delivery id header, so a captured body can be replayed
  under a new id; the clocks make that a no-op for installation events.
- **Everything starts switched off.** `reviews_enabled` and
  `sandbox_approved` default to false in the model and in the database, no
  webhook can switch them on, and removal switches them off.
- **Payloads are kept as short as possible.** Only while queued, at most
  24 hours, enforced by a constraint; never in a job, a log or an error
  column.
- **Logs hold ids, not content.** No payload, no account or repository
  names, no exception messages.
- **Synthetic checks cannot touch real rows.** Ids far above GitHub's
  range plus a fixed account name; cleanup matches both.
- **Tests never reach real systems.** No GitHub call (respx), a throwaway
  PostgreSQL and Redis guarded by allowlists, no `.env`.

### Cost notes

- **Money spent in Phase 1: none.** GitHub Apps, webhooks and the GitHub
  API are free at this volume. No paid service was added.
- **OpenAI: still no call possible.** There is no client and no key;
  `OPENAI_LIVE` stays false.
- **GitHub rate limits are respected by design.** One token per
  installation and scope per hour instead of one per request.
- **Storage is bounded.** Payloads leave after processing or 24 hours,
  finished delivery rows after 30 days, a body is at most 1 MiB.
- **Work is bounded.** At most 5 attempts per delivery, 4 jobs in
  parallel, 60 seconds per job, a sweep of at most 200 rows per minute.

### What I should be able to explain in an interview

1. GitHub App versus OAuth App versus personal access token, and why an
   installation token is the right credential for a multi-user tool.
2. What a JWT is, what RS256 means, and why the App's JWT lives only
   minutes.
3. How the token cache key is built and why scope is part of it.
4. Why a cached token is refreshed before it expires, and who deletes it.
5. How an HMAC signature proves the sender, why it is checked on the raw
   bytes before parsing, and what a constant-time comparison prevents.
6. Why a webhook endpoint answers 202 and does the work in a worker.
7. At-least-once delivery, idempotency, and how the two together give
   "effectively once".
8. The inbox pattern: database as source of truth, queue as a hint, and a
   sweep that repairs every gap.
9. Why an attempt is two transactions, and what a lease by timestamp and
   a fencing token are.
10. `FOR UPDATE`, `SKIP LOCKED` and `ON CONFLICT`, each with the problem
    it solves here.
11. What a poison message is and where it ends up.
12. How event clocks keep late, duplicate and out-of-order events from
    restoring access, and why a tie goes to the removal.
13. Why uninstall is final and why removed rows are marked, not deleted.
14. Why migrations instead of `create_all`, and how a test keeps models
    and migrations from drifting.
15. What belongs in a CHECK constraint instead of application code.
16. The cache invalidation race and how a counter plus an atomic script
    closes it.
17. Why a cache is cleared inside the transaction before the commit, and
    what happens when the cache is down.
18. How long a payload is kept, why it is kept at all, and what enforces
    the limit.
19. How layer rules are enforced by tests, and what a mutation check
    proves about the tests themselves.

## 2026-12-23 - Phase 2.1: Sign in with GitHub (login, callback, one-time state)

### Built

CodeSage can now find out which GitHub account sits in front of the
browser. It does not remember the answer yet: users and sessions are
Phase 2.2.

- **`GET /auth/github/login?next=`**: checks `next`, creates a one-time
  state, a browser cookie value and a PKCE secret, stores them in Redis
  for 10 minutes and redirects the browser to GitHub.
- **`GET /auth/github/callback`**: reads and deletes the state in one
  step, compares the cookie, exchanges the code for a user token (server
  to server), asks GitHub who the token belongs to, logs
  `github_login_verified` with the numeric GitHub id, drops the tokens and
  redirects to `next`.
- **Failures** end on `/login?error=<word>` with one of four fixed words:
  `state_invalid`, `access_denied`, `github_error`, `unavailable`.
- **Two settings**: `GITHUB_APP_CLIENT_SECRET` and `APP_BASE_URL` (the
  address the browser uses; https, or http for this machine only).
- **Local only**: both routes answer 404 in production and for any
  `APP_BASE_URL` that is not this machine, and 503 without a client
  secret. They stay closed to the public until rate limiting exists
  (Phase 4.5).
- **Vite dev proxy**: the frontend dev server passes `/api` and `/auth` on
  to the API, so pages, API and sign-in share one address
  (`http://127.0.0.1:5174`), as they will behind Caddy.
- **`uv run poe github-check`** also prints whether sign-in is configured
  and the callback URL to register at GitHub. Never the secret.

Changed against the plan and against earlier steps:

- Production now requires an https `APP_BASE_URL` (the default is the
  local http address).
- The cookie is called `__Host-codesage_oauth` wherever it is `Secure`,
  and `codesage_oauth` on plain http.
- The sign-in client does not follow HTTP redirects.
- The guard test "no GitHub address in the settings" now allows
  `app_base_url` by name and also forbids settings for the two OAuth
  addresses.
- `redis_result` (await a value if it is awaitable) was added to
  `core/redis_client.py`.
- No new dependency: the requests go through githubkit's generic request
  function.

Result of the checks: ruff clean, mypy --strict clean (114 files),
**1,272 tests pass** (336 more than after Phase 1; 2 POSIX-only tests run
in CI), measured coverage **98.80%** (2679 statements, 21 missed; 494
branches), all hooks pass, frontend lint, test and build pass. A mutation
check broke 59 rules on purpose, one at a time (no expiry, state readable
twice, cookie not compared, `next` not decoded, backslash allowed,
redirects followed, cookie readable by scripts, gate removed, login name
logged, and so on): all 59 were caught. The real API was run as a process
with dummy settings against the test containers (28 checks; no request to
GitHub). The new tests found two defects in the new code before it was
ever run for real: an `error` value that is not text crashed the exchange,
and a refused profile travelled along inside the exception. Manually
verified: a real sign-in with the development GitHub App ends on `/` and
logs the right GitHub id, a replayed callback link ends on
`/login?error=state_invalid`, and `?next=https://evil.example` ends on
`/`.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/auth/pkce.py` | PKCE: a random verifier and its S256 challenge. |
| `backend/src/app/auth/redirects.py` | `safe_next_path` (is `next` a plain path on CodeSage?) and `join_origin`. |
| `backend/src/app/auth/state_store.py` | `OAuthStateStore`: `issue` and `consume` on Redis. |
| `backend/src/app/github/oauth.py` | The two GitHub addresses, `build_authorize_url`, `GitHubOAuthClient` (`exchange_code`, `get_user`), `GitHubUser`, `UserTokens`. |
| `backend/src/app/github/errors.py` | New: `OAuthExchangeError`, `UserTokenRejectedError`. |
| `backend/src/app/services/login.py` | `GitHubLoginService` (`start`, `finish`), the four failure words, the `LoginCompletion` hook for Phase 2.2. |
| `backend/src/app/api/routes/auth.py` | The two routes: redirects, headers, cookie. No logic. |
| `backend/src/app/api/deps.py` | `get_login_service` (the 404 / 503 gate), `get_state_cookie`. |
| `backend/src/app/core/config.py` | The two settings, their validation, `sign_in_allowed_here`, `secure_cookies`, `oauth_callback_url`. |
| `backend/src/app/main.py` | Builds the login service at startup; registers the routes without a version prefix. |
| `backend/src/app/github/check.py` | Prints the sign-in facts. |
| `frontend/vite.config.ts` | Dev and preview proxy for `/api` and `/auth`. |
| `.env.example`, `README.md` | The settings and the setup steps at GitHub. |
| `backend/tests/support/oauth.py` | Dummy values, mocked GitHub answers, an in-memory state store. |
| `backend/tests/test_auth_redirects.py` | `next` validation and PKCE. |
| `backend/tests/test_oauth_state.py` | The state store against the test Redis. |
| `backend/tests/test_github_oauth.py` | What is sent to GitHub and how every kind of answer is handled (respx). |
| `backend/tests/test_login_service.py` | Every path through `start` and `finish`, and what the logs hold. |
| `backend/tests/test_auth_api.py` | The routes over HTTP: cookie flags, headers, gates, the whole flow through Redis. |
| `backend/tests/test_auth_setup.py` | Settings, wiring, and guards that read the source. |

### How it works

```text
browser                         CodeSage API                    GitHub
   |  GET /auth/github/login?next=/repos/7                         |
   |------------------------------>|                               |
   |                               | next -> safe path             |
   |                               | state, cookie value, verifier |
   |                               | Redis: SET <hash of state>    |
   |                               |        EX 600 NX              |
   |  302 github.com/login/oauth/authorize?client_id, redirect_uri,|
   |      state, code_challenge, code_challenge_method=S256        |
   |  Set-Cookie: codesage_oauth=<cookie value>; HttpOnly; Lax     |
   |<------------------------------|                               |
   |  sign in, approve ------------------------------------------->|
   |  302 /auth/github/callback?code=...&state=...                 |
   |<--------------------------------------------------------------|
   |  GET /auth/github/callback (cookie sent along)                |
   |------------------------------>|                               |
   |                               | Redis: GETDEL <hash of state> |
   |                               | compare hash of cookie value  |
   |                               | POST code + client secret     |
   |                               |      + verifier ------------->|
   |                               |<------------- user token -----|
   |                               | GET /user (Bearer) ---------->|
   |                               |<------------- id, login ------|
   |                               | log id, drop the tokens       |
   |  302 /repos/7, cookie removed |                               |
   |<------------------------------|                               |
```

**Three secrets, three ways.** `start` creates three random values of 32
bytes each. The *state* goes to GitHub in the URL and comes back in the
URL. The *cookie value* stays in this browser. The *PKCE verifier* never
leaves the server until the exchange. An attacker who sees one of them
does not have the others.

**The state store.** The Redis key is
`codesage:auth:oauth_state:v1:<SHA-256 of the state>` and the value is
JSON with `next`, the verifier and the SHA-256 of the cookie value. So
Redis holds no state and no cookie value in the clear. `SET ... EX 600 NX`
gives every entry an expiry and never overwrites one. `consume` checks
the shape of the state first (a malformed one makes no Redis call), then
runs `GETDEL`: read and delete in one command. Of eight callbacks that
arrive at the same moment exactly one gets the entry. The cookie is
compared after that, with `hmac.compare_digest`, so a wrong cookie uses
the state up as well.

**Why the cookie.** The state alone proves "this callback belongs to a
sign-in that CodeSage started". It does not prove "started in THIS
browser". An attacker can start a sign-in, approve it with their own
GitHub account, and send the finished callback link to a victim. Without
the cookie the victim would be signed in as the attacker (login CSRF).
The victim's browser has no matching cookie, so the link ends on
`state_invalid`.

**PKCE.** The authorize URL carries only the SHA-256 of the verifier (the
challenge). The exchange carries the verifier itself. GitHub compares the
two, so a code that leaks from the redirect URL cannot be exchanged by
someone who does not have the verifier.

**The exchange.** `POST https://github.com/login/oauth/access_token` with
a JSON body (client id, client secret, code, `redirect_uri`, verifier)
and `Accept: application/json`. Nothing secret is in the URL or in a
header. It is sent once: a code works one time. Redirects are not
followed, because a 307 or 308 would repeat the body, with the client
secret, to another address. GitHub reports a refused code as HTTP 200
with an `error` field; only names from a fixed list are kept, anything
else becomes `other`, and GitHub's free text is thrown away.

**The profile.** `GET https://api.github.com/user` with the user token as
Bearer. Four fields are kept: `id`, `login`, `name`, `avatar_url`. The id
is the identity (a login name can be changed and reused). No email.

**`next`.** `safe_next_path` accepts only a plain path on CodeSage: it
starts with one `/`, uses a small set of characters, has no backslash,
no control or invisible characters, no `//`, no `.` or `..` segments, no
scheme, no host, and does not point back into `/auth/` or `/webhooks/`.
The same checks run on every decoded form (up to three rounds of
percent-decoding, strict UTF-8). A value that keeps changing, or has a
broken `%` escape, is replaced by `/`. A bad `next` is never an error:
the sign-in goes on and ends on `/`. `join_origin` then checks once more
that the final address has the same scheme, host and port as
`APP_BASE_URL`.

**Where addresses come from.** `redirect_uri` and every redirect target
are built from `APP_BASE_URL`. The `Host` header of the request is never
used, so a forged header cannot move a redirect.

**The gate.** `get_login_service` runs before both handlers:
`sign_in_allowed_here` is false (production, or a base URL that is not
loopback) gives `NotFoundError`, exactly like a path that does not exist;
no service (no client id or secret) gives 503.

**Logs.** Four events: `github_login_started`, `github_login_verified`
(with `github_user_id`), `github_login_failed` (with `outcome`, `step`
and a fixed `reason` or the class name of the error) and
`github_login_unavailable`. No code, state, cookie value, verifier,
secret, token or login name. The request log has the path without the
query string (Phase 0.3), so the callback's `code` and `state` do not
reach it either.

### Key concepts

- **GitHub App user authorization**: the web flow of OAuth 2.0
  (authorization code grant). The user proves who they are to GitHub, and
  GitHub hands CodeSage a code that only the server can turn into a token.
- **State**: a random value the app sends along and expects back. It ties
  the callback to a sign-in the app started.
- **Login CSRF**: tricking a victim's browser into finishing the
  attacker's sign-in.
- **PKCE (S256)**: proof that the party exchanging the code is the one
  that started the flow.
- **Single use through an atomic command**: `GETDEL` leaves no moment
  between "read" and "delete" in which a second request could read too.
- **Open redirect**: a parameter that makes a trusted site send the
  browser to another site. The defence is an allow-list ("a plain path"),
  not a block-list of known tricks.
- **Cookie flags**: `HttpOnly` (no script can read it), `Secure` (https
  only), `SameSite=Lax` (sent on a top-level navigation from another
  site, not on embedded requests), the `__Host-` prefix (the browser
  itself insists on `Secure`, `Path=/` and no `Domain`).
- **Constant-time comparison**: comparing secrets in a way whose duration
  does not depend on where they differ.

### Decisions

- **Two settings**, `GITHUB_APP_CLIENT_SECRET` and `APP_BASE_URL`. The
  base URL must be a bare origin: https, or http for loopback only.
- **One browser address with a proxy** (`http://127.0.0.1:5174`). Cookies
  then belong to one origin and no CORS is needed, in development as in
  production.
- **Phase 2.1 ends with a verified identity and nothing stored.** The
  service has a completion hook; 2.2 plugs in "create the user and the
  session".
- **PKCE and the browser cookie in addition to the client secret.**
  Each closes a different gap and both are cheap.
- **No new dependency.** githubkit's generic request reaches an absolute
  address; adding httpx as a runtime dependency was not needed.
- **Rate limiting stays in Phase 4.5**, so the routes are local-only
  until then.
- **Fixed failure words in the redirect**, never GitHub's or the query's
  own text.
- **Errors are raised outside the `except` block** in the GitHub client,
  so the library's exception (which holds the request, and the request
  holds the client secret) is not attached to ours.
- **Rejected: a signed, stateless state cookie without Redis.** It needs
  no storage, but it cannot be single-use: the same callback link would
  work again until the signature expires. Redis with `GETDEL` makes
  "once" a fact, and Redis is already part of the stack.

### Commands (PowerShell)

```powershell
# Inside backend/. In .env: GITHUB_APP_CLIENT_SECRET and
# APP_BASE_URL=http://127.0.0.1:5174. At GitHub, on the App's page:
# Callback URL http://127.0.0.1:5174/auth/github/callback
uv run poe up
uv run poe github-check   # "client id and client secret are set" + the callback URL
uv run poe dev            # terminal 1: the API on 8100

# Terminal 2, inside frontend/:
npm.cmd run dev           # the frontend on 5174, with the proxy

# Browser (127.0.0.1, not localhost):
#   http://127.0.0.1:5174/auth/github/login            -> GitHub -> /
#   reload the callback URL                             -> /login?error=state_invalid
#   http://127.0.0.1:5174/auth/github/login?next=https://evil.example -> /

uv run poe test-up
uv run pytest tests/test_oauth_state.py tests/test_auth_api.py -v
uv run poe test-down
```

### Interview Q&A

**Q: What is the `state` parameter in OAuth for, and is it enough?**
A: It ties the callback to a sign-in that my application started, so a
callback made up by someone else is refused. I store it in Redis with a
ten-minute expiry and read it with `GETDEL`, so it works exactly once.
It is not enough alone, because the attacker can start a real sign-in
and hand the finished link to a victim. That is login CSRF: the victim
ends up in the attacker's account. So I also set an HttpOnly cookie when
the sign-in starts, store its hash next to the state, and compare both
at the callback. The link then only works in the browser that started
it.

**Q: You already have a client secret. Why PKCE as well?**
A: They protect different things. The client secret proves that the
exchange comes from my server. PKCE proves that it belongs to the
sign-in that produced this code: the authorize request carries a hash of
a random verifier, and the exchange carries the verifier. A code that
leaks, for example from a browser history or a log, is useless without
the verifier, which never left my server. It costs two small functions,
and GitHub supports S256.

**Q: How do you stop an open redirect in a `next` parameter?**
A: I do not try to list the bad cases. I define the one good shape, a
plain path on my own site, and replace everything else with `/`. The
value must start with a single slash and use a small set of characters;
no backslash, no control characters, no double slash, no dot segments,
no scheme or host. Because a browser or a proxy may decode the value
again, I run the same checks on every decoded form, a few rounds deep,
with strict UTF-8, and a value that keeps changing is refused. At the
end I join it to my configured base URL and check that scheme, host and
port are still mine. The base URL comes from the settings, never from
the Host header.

### Gotchas

- GitHub answers a refused code with **HTTP 200** and an `error` field.
  Checking the status code alone would treat it as success.
- Without `Accept: application/json` the token address answers
  form-encoded text.
- githubkit follows redirects by default. `follow_redirects=False` is set
  for the sign-in client.
- `raise X from None` hides `__cause__`, but `__context__` still points at
  the original exception. To carry nothing along, remember the problem
  and raise after the `except` block.
- `value in some_frozenset` raises `TypeError` when the value is a list.
  JSON can deliver a list where a name was expected.
- `urllib.parse.unquote` quietly repairs invalid UTF-8. Use
  `errors="strict"` when the result is checked for safety.
- `str.isprintable()` is false for control characters and for invisible
  Unicode such as zero-width spaces and direction marks.
- `localhost` and `127.0.0.1` are different hosts for a cookie. Start and
  finish a sign-in on the same one.
- `SameSite=Strict` would not send the cookie on the way back from
  github.com. `Lax` does, for a top-level GET.
- Pydantic's strict integer refuses `True`, although `True` is an `int`
  in Python.
- One sign-in at a time per browser: a second login replaces the cookie
  of the first.
- The linter reads "TOKEN" in a constant such as `ACCESS_TOKEN_URL` and
  suspects a password; the secret scanner flags the example values from
  RFC 7636. Both exceptions are marked and explained where they stand,
  and a project test insists on the dummy label.
- httpx deprecates `cookies=` on a single request. Tests set cookies on
  the client.
- With `changeOrigin: false` the Vite proxy keeps the browser's `Host`
  header. The API does not use it anyway.

## 2026-12-24 - Phase 2.2: users, encrypted credentials, sessions, /me, logout, CSRF

### Built

A sign-in is now remembered. CodeSage keeps a user row, the user's GitHub
tokens (encrypted) and a login session, and the browser holds a session
cookie.

- **Three tables** (migration `0003`): `users`, `user_credentials`,
  `sessions`.
- **The callback finishes the sign-in**: user created or updated, tokens
  stored encrypted, the browser's previous session ended, a new session
  created, sessions over the limit ended. All in one transaction. Then the
  session cookie is set.
- **`GET /api/v1/me`**: the signed-in user (ids, login, name, picture
  address), when the session ends at the latest, and the CSRF token.
  `Cache-Control: no-store`. 401 without a valid session.
- **`POST /auth/logout`**: ends the session on the server and removes the
  cookie. 204.
- **CSRF check** for every request with a session that can change
  something, in the one dependency that turns the cookie into a user.
- **Three settings**: `TOKEN_ENCRYPTION_KEYS` (one or more Fernet keys;
  required in production), `SESSION_MAX_AGE_HOURS` (168),
  `SESSION_IDLE_HOURS` (24).
- **Two commands**: `uv run poe new-encryption-key` and
  `uv run poe rotate-encryption-keys`.
- **A worker job** deletes sessions that ended more than 7 days ago, once
  an hour.
- **Still local only**: `/api/v1/me` and `/auth/logout` are behind the
  same gate as sign-in (404 in production and for an address that is not
  this machine).

Changed against the plan and against earlier steps:

- `build_login_service` moved from `services/login.py` to
  `services/accounts.py` (the two modules would otherwise import each
  other). The Phase 2.1 placeholder `discard_login` is gone; the
  completion step is now a required argument.
- Sign-in answers 503 without an encryption key, and production does not
  start without one.
- Every error answer of the API now carries `Cache-Control: no-store`.
- A logout without a valid session answers 204 and leaves the cookie
  alone.
- The session model is `UserSession` in `models/user_session.py`
  (`Session` is SQLAlchemy's own word).
- The log filter also blanks fields whose name contains `encryption_key`,
  `fernet` or `csrf`.
- Not in the plan: the rotation command and the hourly clean-up job.
- No new dependency (`cryptography` was already installed).

Result of the checks: ruff clean, mypy --strict clean (142 files),
**1,651 tests pass** (379 more than after Phase 2.1; 2 POSIX-only tests
run in CI), measured coverage **98.91%** (3349 statements, 24 missed; 602
branches), all hooks pass, frontend lint, test and build pass. A mutation
check broke 72 rules on purpose, one at a time (CSRF check skipped, token
accepted from the query string, Origin check removed, comparison not in
constant time, session token stored unhashed, expiry, idle limit or
"revoked" ignored, limit not enforced, previous session kept, transaction
split, binding to user or purpose removed, `no-store` removed, cookie
readable by scripts, gate removed, and so on): all 72 were caught, and
all 85 source files were byte-identical afterwards. The real API and both
commands were run as processes with dummy settings against the test
containers (42 checks; no request to GitHub). Manually verified: a real
sign-in sets the session cookie, `/api/v1/me` shows the user, a logout
without the CSRF header answers 403, with it 204, and `/api/v1/me` then
answers 401.

Two things the new tests found:

- **My dummy test keys were flawed.** Three keys that differed only in
  the last byte shared their signing half, so about 1 "wrong key"
  decryption in 256 looked valid and two full test runs failed. The dummy
  keys now differ in both halves, and a test checks that. This was a fault
  of the test data, not of the application.
- **The log filter had a gap**: a field named `encryption_key` or `csrf`
  would not have been blanked. No code logs such a field; the filter is
  the second line of defence and now covers them.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/auth/token_cipher.py` | `TokenCipher`: encrypt, decrypt, `is_current`, `reencrypt`; `generate_key`. The only module that uses Fernet. |
| `backend/src/app/auth/session_tokens.py` | New session token, its shape check, its SHA-256, and the CSRF token derived from it. |
| `backend/src/app/auth/csrf.py` | `check_request` and `same_origin`. Pure functions, no framework. |
| `backend/src/app/models/user.py`, `user_credential.py`, `user_session.py` | The three tables. |
| `backend/src/app/migrations/versions/0003_users_credentials_sessions.py` | Creates them; the downgrade drops them. |
| `backend/src/app/repositories/users.py` | `upsert_github_user` (one statement; leaves the user row locked). |
| `backend/src/app/repositories/user_credentials.py` | Save, read, lock a page, replace ciphertexts. Sees ciphertext only. |
| `backend/src/app/repositories/sessions.py` | Create, find a valid one, record use, revoke, enforce the limit, purge. |
| `backend/src/app/services/accounts.py` | `LoginRecorder` (the one transaction of a sign-in) and `build_login_service`. |
| `backend/src/app/services/sessions.py` | `SessionService`: `authenticate`, `sign_out`, `purge`; `SignedInUser`. |
| `backend/src/app/services/credentials.py` | `UserCredentialService`: `load` and `rotate`; `encrypt_tokens`, `decrypt_tokens`. |
| `backend/src/app/services/login.py` | `finish` hands user, tokens and the previous session to the completion step and returns the new session. |
| `backend/src/app/api/deps.py` | `get_session_service` (the gate), `get_session_cookie`, `get_optional_user` (authentication and CSRF check), `get_current_user`. |
| `backend/src/app/api/routes/me.py` | `GET /api/v1/me`. |
| `backend/src/app/api/routes/auth.py` | Sets the session cookie in the callback; `POST /auth/logout`. |
| `backend/src/app/api/error_handlers.py` | `no-store` on error answers. |
| `backend/src/app/core/config.py` | The three settings and their validation; `encryption_keys()`. |
| `backend/src/app/core/errors.py` | `ForbiddenError`, `CsrfFailedError`. |
| `backend/src/app/core/logging.py` | Three more name parts in the log filter. |
| `backend/src/app/jobs/sessions.py`, `jobs/worker.py`, `jobs/queue.py` | The hourly clean-up job. |
| `backend/src/app/cli/new_key.py`, `cli/rotate_keys.py` | The two commands. |
| `backend/src/app/github/check.py` | `github-check` also says whether an encryption key is set. |
| `backend/src/app/main.py` | Builds the session service and the login service at startup; registers `/me`. |
| `.env.example`, `README.md`, `backend/pyproject.toml` | The settings, the documentation, the two poe tasks. |
| `backend/tests/support/keys.py`, `support/accounts.py` | Dummy keys; a hand-moved clock, helpers, an in-memory session service. |
| `backend/tests/test_token_cipher.py` | Round trip, wrong key, changed bytes, moved to another user or purpose, several keys. |
| `backend/tests/test_session_tokens.py` | Tokens, hash, CSRF token, every branch of the CSRF check. |
| `backend/tests/test_session_settings.py` | Key validation and session lifetimes. |
| `backend/tests/test_accounts.py` | What a sign-in writes; all-or-nothing; the limit under simultaneous sign-ins; table constraints. |
| `backend/tests/test_sessions_service.py` | Expiry, idle limit, sign-out, database outage, clean-up. |
| `backend/tests/test_credentials.py` | Reading tokens back, key rotation, the two commands. |
| `backend/tests/test_session_api.py` | `/me`, logout and the CSRF check over HTTP; the gates; cookie flags. |
| `backend/tests/test_session_flow.py` | Sign-in to sign-out through the real app, the test PostgreSQL and the test Redis (GitHub mocked). |
| `backend/tests/test_session_setup.py` | Guards that read the source: log fields, one transaction per unit of work, who may use the cipher. |

### How it works

```text
GET /auth/github/callback            (GitHub has confirmed the user, 2.1)
  LoginRecorder, ONE transaction:
    1. INSERT users ... ON CONFLICT (github_user_id) DO UPDATE
         -> our user id; the user's row is now locked until commit
    2. upsert user_credentials: Fernet(access token), Fernet(refresh token)
    3. revoke the session this browser brought along, if any
    4. INSERT sessions (SHA-256 of a NEW random token, expires in 7 days)
    5. revoke this user's sessions beyond the 10 newest
  commit, then: Set-Cookie codesage_session=<token>; HttpOnly; SameSite=Lax

GET /api/v1/me                        Cookie: codesage_session=<token>
  get_optional_user:
    SHA-256(token) -> sessions JOIN users
       WHERE not revoked AND expires_at > now AND last_seen_at > now - 24 h
    (last_seen_at is written at most every 5 minutes)
  -> 200 {user, session, csrf_token}, Cache-Control: no-store

POST /auth/logout                     Cookie + X-CSRF-Token: <from /me>
  get_optional_user: the same lookup, then, because the method is POST:
    Origin (if sent) == APP_BASE_URL ?  Sec-Fetch-Site != cross-site ?
    X-CSRF-Token == HMAC(session token) ?        any "no" -> 403
  sessions.revoked_at = now -> 204, cookie removed
```

**The session token.** 32 random bytes from `secrets`, 43 characters in
URL-safe base64. The browser gets the token; the database gets only its
SHA-256 (32 bytes, unique). A lookup hashes the cookie value and searches
by the hash. A copy of the database therefore signs nobody in. Because
the token is random and long, a plain fast hash is enough: there is
nothing to guess, unlike a password.

**When a session ends.** Seven days after sign-in whether it was used or
not; after 24 hours without use; at logout; when the same browser signs
in again; or when it is the oldest of more than ten. All conditions are
in the one query that looks the session up, so there is no state in
which an ended session still works.

**The limit and why it is safe.** Step 1 is
`INSERT ... ON CONFLICT DO UPDATE`. PostgreSQL locks the row it inserts
or updates until the transaction ends. A second sign-in of the same user
waits at step 1 until the first has committed, then sees the first one's
session and counts correctly. Sign-ins of different users lock different
rows and do not wait for each other. A test runs the same steps without
that lock and ends with seven valid sessions against a limit of two.

**One transaction.** `async with session_factory() as session,
session.begin():` commits when the block ends and rolls everything back
when anything inside raises. A failure at any step leaves no user
without tokens and no tokens without a session, and the browser lands on
`/login?error=unavailable` without a cookie. Repositories never commit;
the service decides where a unit of work begins and ends.

**The CSRF token.** `base64url(HMAC-SHA256(key = session token,
message = "codesage:csrf:v1"))`. Nothing is stored: the server computes
it again on every request. It differs for every session and cannot be
turned back into the session token. The frontend reads it from `/me` and
sends it in the header `X-CSRF-Token`. Another site can make the browser
send a request with the cookie, a query string and form fields, but not
with a custom header, and it cannot read `/me` (same-origin policy). The
check lives in `get_optional_user`, the only place where a cookie becomes
a user, so no route can learn who the user is without passing it.

**Encrypted tokens.** Fernet is AES-128-CBC plus HMAC-SHA256: the value
cannot be read and cannot be changed without the key. What is encrypted
is a small JSON envelope `{"u": user id, "p": "access" or "refresh",
"v": token}`. On reading, user id and purpose must match the row and the
column. A ciphertext copied into another user's row, or from the refresh
column into the access column, therefore does not open, although the key
is the right one. A value that no key opens is treated as "no tokens
stored": the user signs in again.

**Key rotation.** `TOKEN_ENCRYPTION_KEYS=<new>,<old>`: the first key
encrypts, all keys decrypt. `rotate-encryption-keys` walks the table in
pages of 100, locks each page (`FOR UPDATE`), re-encrypts every row that
the first key alone cannot open, and commits page by page. It prints
counts only, can be stopped and run again, and overwrites nothing it
cannot read. After it, the old key can be removed.

**When the database is down.** `authenticate` answers 503, not 401. A
short outage must not look like "your session has expired" and send
every user to the login page.

**Logs.** Eight events, with ids, counts, yes/no and fixed words only:
`user_signed_in`, `user_signed_out`, `csrf_rejected` (with the reason),
`session_check_unavailable`, `user_tokens_unreadable`,
`encryption_keys_rotated`, `ended_sessions_purged`,
`session_purge_error`. No token, key, CSRF token, cookie value or login
name. A guard test lists every allowed field and value expression.

### Key concepts

- **Server-side session**: the cookie is only a random reference; the
  truth is a row in the database, which can be ended at any moment.
- **Storing a hash of a token**: what the database holds cannot be used
  to sign in.
- **Absolute and idle timeout**: two separate limits. One bounds the life
  of a stolen cookie, the other ends forgotten sessions.
- **Session fixation**: an attacker plants a session id and waits for the
  victim to sign in with it. Defence: a new token at every sign-in, never
  a value the browser brought along.
- **CSRF**: another site makes the victim's browser send a request that
  carries the victim's cookie. Defence in layers: `SameSite=Lax`, the
  `Origin` check, and a token in a custom header.
- **Authenticated encryption**: encryption that also detects changes
  (here: Fernet).
- **Binding a ciphertext to its place**: the user id and the purpose are
  part of what is encrypted, so the value is useless anywhere else.
- **Key rotation with a key ring**: several keys can read, one writes.
- **Row lock as a queue**: `ON CONFLICT DO UPDATE` or `FOR UPDATE` makes
  transactions about the same row run one after the other.
- **Unit of work**: several writes that succeed or fail together.

### Decisions

- **Sessions in PostgreSQL, not in Redis.** They must survive a Redis
  restart and belong in the same transaction as the user and the tokens.
- **7 days absolute, 24 hours idle, at most 10 per user.** The lifetimes
  are settings (idle may not exceed the maximum; the maximum is capped at
  30 days).
- **Both GitHub tokens are stored**, encrypted. Refreshing them is
  Phase 2.3.
- **The CSRF token is derived, not stored, and reaches the frontend
  through `/me`.** "No token to the frontend" in CLAUDE.md is read as:
  no GitHub token, no session token, no key.
- **Logout ends the session, not the account.** The stored tokens stay;
  the access sync needs them whether or not a browser is open.
- **A logout without a valid session does not clear the cookie.** That is
  the branch a forged cross-site request reaches, and it must not be able
  to sign anyone out.
- **No frontend work yet.** The dashboard is Phase 11.
- **The first key encrypts; a lost key loses only stored tokens.** Users
  sign in again; nothing else depends on the key.
- **Rejected: a stateless signed session cookie (JWT).** It needs no
  table and no lookup, but it cannot be ended: logout would only delete
  the browser's copy, a stolen cookie would work until it expires, and
  "at most ten sessions" could not be enforced. A session row makes
  logout and revocation real.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe new-encryption-key        # prints a key; put it into .env as
                                     # TOKEN_ENCRYPTION_KEYS (never into a chat)
uv run poe up
uv run poe db-upgrade                # 0002 -> 0003
uv run poe db-current                # 0003 (head)
uv run poe github-check              # "client id, client secret and encryption key are set"
uv run poe dev                       # terminal 1: the API on 8100

# Terminal 2, inside frontend/:
npm.cmd run dev

# Browser (127.0.0.1, not localhost):
#   http://127.0.0.1:5174/api/v1/me           -> 401
#   http://127.0.0.1:5174/auth/github/login   -> GitHub -> /
#   http://127.0.0.1:5174/api/v1/me           -> the user, csrf_token
# DevTools console:
#   fetch('/auth/logout', {method: 'POST'}).then(r => console.log(r.status))      // 403
#   fetch('/api/v1/me').then(r => r.json()).then(m => fetch('/auth/logout',
#     {method: 'POST', headers: {'X-CSRF-Token': m.csrf_token}}))
#     .then(r => console.log(r.status))                                           // 204

# Replace the key: put the new one FIRST in .env (<new>,<old>), restart, then
uv run poe rotate-encryption-keys    # counts only; afterwards remove <old>

uv run poe test-up
uv run pytest tests/test_accounts.py tests/test_session_flow.py -v
uv run poe test-down
```

### Interview Q&A

**Q: Why a session row in the database and not a JWT in the cookie?**
A: Because I need to be able to end a session. With a signed, stateless
cookie the server has no record: logout only deletes the browser's copy,
and a stolen cookie keeps working until it expires. I store a random
token in an HttpOnly cookie and only its SHA-256 in PostgreSQL. Every
request looks the hash up with the conditions "not revoked, not expired,
used within the last day" in one indexed query. Logout sets `revoked_at`
and the very next request is refused. The price is one small query per
request, which is cheap next to everything else a request does.

**Q: How does your CSRF protection work, and why is the cookie not
enough?**
A: The browser attaches the cookie to requests that other sites trigger,
so the cookie proves who the user is but not that my own page sent the
request. I check three things for every request that can change
something: the `Origin` header, if present, must be my own address;
`Sec-Fetch-Site: cross-site` is refused; and a header `X-CSRF-Token`
must hold a token that is an HMAC of the session token. My page reads
that token from `/me`. Another site cannot read `/me` and cannot set a
custom header on a cross-site request. I accept the token only in the
header, never in a query string or form field, and I compare in constant
time. The check sits in the single dependency that turns a cookie into a
user, so a new route cannot forget it.

**Q: Two sign-ins of the same user arrive at the same moment. How do you
keep "at most ten sessions" true?**
A: The first statement of the sign-in transaction is an upsert of the
user row, `INSERT ... ON CONFLICT DO UPDATE`. That leaves the row locked
until commit, so the second sign-in waits there. When it continues, the
first one's session is committed and visible, and "end everything beyond
the ten newest" counts correctly. Without the lock, each transaction
would count before the other had committed and both would keep their
session. I have a test for both cases: sixteen simultaneous sign-ins end
with exactly ten valid sessions, and the same steps without the lock end
with too many.

### Gotchas

- A Fernet key is two keys: the first 16 bytes sign, the last 16
  encrypt. Test keys that share the first half pass each other's
  integrity check, and then about 1 wrong decryption in 256 happens to
  end in valid padding. Symptom: a test that fails once in a few hundred
  runs.
- `MultiFernet` tries its keys in order and returns the first result
  that passes the integrity check.
- `SameSite=Lax` does not send the cookie on a cross-site POST. A forged
  logout therefore arrives without a session, which is why that branch
  must not clear the cookie.
- An `Origin` header may be the word `null` (sandboxed frames, some
  redirects). It is not our origin.
- `request.headers.get(...)` returns one value of a repeated header.
  `getlist` returns all of them; a repeated header is refused.
- `xmax = 0` in `RETURNING` tells whether an upsert inserted (true) or
  updated (false). mypy needs the column type spelled out:
  `literal_column("(xmax = 0)", Boolean)`.
- `secure=True` cookies and the `__Host-` prefix need https; on plain
  http for this machine the cookie has the plain name.
- A test that demonstrates a race must hold the transactions open on
  purpose (two barriers), or its result depends on timing.
- Deselecting a test file in pytest does not stop it from being imported;
  `--ignore` does.
- Under READ COMMITTED every statement sees what was committed before
  that statement began, not before the transaction began.
- This FastAPI version keeps included routers as their own objects:
  `app.routes` does not list their routes one by one. A guard that needs
  every route reads the routers of the route modules and compares with
  the OpenAPI paths.
- A background check that changes source files can outlive a sleeping
  computer. Before judging "the tree differs", look whether the process
  is still running.

## 2026-12-24 - Phase 2.3: access sync, token refresh, revocation

### Built

CodeSage now knows which repositories a signed-in user may see, and it
knows it only because GitHub said so a short while ago.

- **One table** (migration `0004`): `repo_access` (user, repository,
  the installation the repository was listed under, permission, time of
  the sync that wrote the row). Three new times on `users`:
  `access_synced_at`, `access_sync_requested_at`, `access_sync_retry_at`.
- **The access sync** (a worker job per user): get a working token, ask
  GitHub with the user's own token for their installations and the
  repositories of each, then replace the user's rows in one transaction.
- **When it runs**: right after sign-in, every 15 minutes while the user
  has a live session, and soon after an installation event the user
  caused. A dispatcher job runs every minute, queues who is due and
  deletes rows that are too old.
- **Fail closed**: a row counts only while the user's last complete sync
  is younger than 45 minutes, only if that sync wrote it, and only if the
  repository and its installation are still active.
- **Token refresh**: an access token that expires within 5 minutes is
  renewed first, under the user's row lock, with exactly one request.
- **Revocation**: a `github_app_authorization` (revoked) event, a 401
  from GitHub, a dead refresh token, or tokens that expired with nothing
  to renew them delete the stored tokens and the access rows and end
  **all** sessions of that user. The account row stays.
- **Installation events take access away at once**: uninstall, suspend
  and "repositories removed" delete the affected rows of all users in
  the transaction of the event.
- **Two settings**: `ACCESS_SYNC_INTERVAL_MINUTES` (15, 5-60) and
  `ACCESS_MAX_AGE_MINUTES` (45, 10-240, at least twice the interval).
- **`GET /api/v1/me`** has a fourth field, `access_synced_at`.
- **One command**: `uv run poe access-check` (overview; `--sync`,
  `--refresh`, `--revoke-event`, `--record-installations`).
- No new dependency.

Changed against the plan:

- `repo_access` has an `installation_id` column. A repository that moved
  to another installation stops counting until the next sync.
- `access_sync_retry_at` ("not again before") replaces the planned
  `access_sync_attempted_at`. It carries the waiting time, which after a
  rate limit is the time GitHub asked for.
- Only GitHub's `bad_refresh_token` ends a user's access. Any other
  refusal of a refresh (wrong client secret, unknown error name) deletes
  nothing: a mistake in our configuration must not wipe every user's
  tokens.
- A revocation event that arrived before the user's latest sign-in is
  stale and ends nothing.
- A queued sync job asks again, when it starts, whether the user is
  still due (`sync_if_due`). See "what the checks found".
- Not in the plan: `access-check --record-installations`, a development
  aid. Webhook delivery is switched off in development, so the database
  never hears of a real installation. The command asks GitHub with the
  user's token and posts each installation to the local API as the
  signed event GitHub would have sent. It refuses to run for an address
  that is not this machine.

Result of the checks: ruff clean, mypy --strict clean (158 files),
**2,011 tests pass** (360 more than after Phase 2.2; 2 POSIX-only tests
run in CI), measured coverage **98.63%** (4364 statements, 43 missed;
802 branches), all hooks pass, frontend lint, test and build pass. A
mutation check broke 110 rules on purpose, one at a time (freshness
check removed, "latest sync" check removed, stale checks removed, lock
taken in the wrong order, waiting time not stored or not honoured,
refresh without re-check, dead token treated as an outage and the other
way round, revocation ending the wrong user's sessions, redirects
followed, retries switched on, permission flags reordered, and so on):
all 110 were caught in the end, and all 94 source files were
byte-identical afterwards. The real API and worker were run as processes
with dummy settings against the test containers (27 checks; no request
to GitHub). Manually verified against the real GitHub: installations
recorded, repositories synced with their permissions, a real token
refresh, a signed synthetic revocation that signed the user out, and a
new sign-in that synced again.

What the checks found:

- **A race between the dispatcher and a running job.** The dispatcher
  read "this user is due" just before a running sync stored its failure,
  and queued a second job when the first had finished. The second job
  asked GitHub again, straight through the waiting time. The sign-in's
  direct enqueue had the same gap. Fixed in the code: the job checks the
  "due" rule itself when it starts, with the same SQL condition the
  dispatcher uses. Only the full test run showed it (one test failed in
  the full run and passed alone).
- **Eight mutations survived the first pass.** Each one removed a second
  line of defence that no test reached, because the first line already
  held: "repository removed", "installation suspended" and "installation
  uninstalled" in the query that decides access and in the query that
  stores rows (the webhook handlers delete the rows anyway), the exact
  age boundary, a repository listed without any permission flag, and a
  never-expiring token that still has a refresh token. Each has a test
  now that builds the state directly.
- **A wrong sentence in the command.** `--refresh` for a user without a
  refresh token printed "GitHub issued a new pair" although GitHub was
  not asked.
- With `auto_retry` switched on (one of the mutations), the GitHub
  library obeyed a mocked `Retry-After: 600` and slept for ten minutes.
  That is the behaviour the client forbids, seen once in practice.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/models/repo_access.py` | `RepoAccess`; `PERMISSION_LEVELS` (read, triage, write, maintain, admin). |
| `backend/src/app/migrations/versions/0004_repo_access.py` | The table, its three foreign keys (all `ON DELETE CASCADE`), the permission check, two indexes; three columns on `users`. |
| `backend/src/app/repositories/repo_access.py` | `replace_user_access`, `delete_user_access`, `delete_installation_access`, `delete_expired_access`, `effective_access` (THE query that decides what counts). |
| `backend/src/app/repositories/users.py` | `lock_user`, `lock_user_by_github_id`, `request_access_sync`, `record_access_sync`, `defer_access_sync`, `clear_access_sync`, `list_due_for_access_sync`, `is_due_for_access_sync`, `list_access_overview`. |
| `backend/src/app/repositories/user_credentials.py`, `sessions.py`, `installations.py` | `lock_credential`, `delete_credential`; `revoke_user_sessions`; `active_installation_ids`. |
| `backend/src/app/github/user_api.py` | `GitHubUserClient` (two listings with paging), `RequestBudget`, permission flags to one role. No retry, no cache, no redirect. |
| `backend/src/app/github/oauth.py` | `refresh_tokens` (one POST, secret in the body). |
| `backend/src/app/github/errors.py` | `TokenRefreshRefusedError`, `UserRequestRefusedError`, `ListingTooLargeError`. |
| `backend/src/app/services/user_tokens.py` | `UserTokenService.access_token_for`: fast path without a lock, refresh under the lock. |
| `backend/src/app/services/access_sync.py` | `AccessSyncService`: `sync_if_due`, `sync_user`, `dispatch`, `overview`; `build_access_sync`. |
| `backend/src/app/services/revocation.py` | `end_github_access`: tokens, rows, sessions and sync times of one user, in the caller's transaction. |
| `backend/src/app/services/installations.py` | Row deletion in both installation handlers; sync request for the sender; `on_authorization`. |
| `backend/src/app/services/credentials.py` | `TokenVault` (seal and open a token pair), so the cipher stays in two services. |
| `backend/src/app/services/accounts.py`, `backend/src/app/main.py` | A sign-in queues the first sync; a queue failure is logged and never fails the sign-in. |
| `backend/src/app/jobs/access.py`, `queue.py`, `worker.py` | `sync_user_access` (one job per user by job id), `dispatch_access_syncs` (cron, every minute). |
| `backend/src/app/cli/access_check.py` | The command. Prints ids, times and counts only. |
| `backend/src/app/api/routes/me.py`, `services/sessions.py` | `access_synced_at`. |
| `backend/src/app/core/config.py`, `.env.example`, `README.md` | The two settings and their rule; documentation. |
| `backend/tests/support/access.py` | `StubGitHub`, `StubOAuth` (accepts each refresh token once), helpers. |
| `backend/tests/test_access_sync.py`, `test_user_tokens.py`, `test_access_revocation.py` | The rules, against the test PostgreSQL, including real concurrency. |
| `backend/tests/test_access_flow.py` | Sign-in -> queue -> worker -> (mocked) GitHub -> database -> `/me`, and the revocation the same way. |
| `backend/tests/test_github_user_api.py` | Paging, permission mapping, every kind of answer; the refresh request. |
| `backend/tests/test_access_setup.py` | Settings, the command, what the tables refuse, and rules about the code itself. |

### How it works

```text
sign-in ----------------------> users.access_sync_requested_at = now
                                 + job "access-sync:<user id>" queued
every minute: dispatcher ------> delete rows older than 45 min
                                 queue every user who is due
installation event (granting) -> sender's access_sync_requested_at = now

job starts -> still due? ------- no --> "not_due", nothing asked
   | yes
   v
1. note started_at
2. token: valid for 5 more minutes? else refresh (lock user, lock tokens,
   look again, ONE request, store the new pair)
3. GitHub: GET /user/installations
           GET /user/installations/{id}/repositories   (known, active ones)
           at most 40 requests and 90 seconds; no transaction open
4. one transaction: lock user, lock tokens
     tokens gone or replaced since step 2?      -> stale, store nothing
     a sync that started later already stored?  -> stale, store nothing
     else: replace the user's rows, access_synced_at = started_at
```

**What counts as access** is decided by one query, `effective_access`.
A row counts if all of this holds:

1. `users.access_synced_at` is younger than the maximum age;
2. the row's `synced_at` equals the user's `access_synced_at` (the last
   complete sync wrote it; anything else is a leftover);
3. the repository is not removed and still belongs to the installation
   the row was listed under;
4. the installation is neither suspended nor uninstalled.

**Failures store nothing and set a waiting time.** GitHub down, an
unexpected answer, an incomplete or too large listing: the old rows stay
and keep ageing, `access_sync_retry_at` says "not before". Default 2
minutes; after a rate limit the time GitHub asked for, at least 1 minute
and at most 1 hour; 30 minutes when the listing is too large. A 403 or
404 for ONE installation's repositories means that installation grants
nothing; the others still count.

**One lock order everywhere**: the user's row, then the token row, then
installations, then access rows. Sign-in, refresh, sync, revocation and
the webhook handlers all follow it, so two of them can wait for each
other but never in a circle.

**Revocation** is one function used from three places (the webhook, a
401 during a sync, a dead refresh). It runs in the caller's transaction:
for the webhook that is the transaction that also marks the delivery as
processed.

### Key concepts

- **Authorization data as a cache with an expiry.** The truth lives at
  GitHub. CodeSage keeps a copy and stamps it with a time; a copy that is
  too old is worth nothing. The opposite ("keep the last known answer
  until told otherwise") fails open: when GitHub or the worker is down,
  removed collaborators would keep their access.
- **User-to-server requests.** The listing is asked with the USER's
  token, not the App's. GitHub then answers with what this user can see
  through this App: the intersection of "the App is installed there" and
  "the user has access there". CodeSage does not compute permissions.
- **Refresh token rotation.** A refresh token works once; using it
  returns a new access token and a new refresh token and kills the old
  pair. Two jobs refreshing at the same moment would make the second one
  fail and look like a revoked user. Hence: lock, look again, one
  request, never retry.
- **Double-checked locking.** The common case (token still good) reads
  without a lock. Only when a refresh seems needed is the lock taken, and
  then the condition is checked a second time, because another job may
  have refreshed while this one waited.
- **Optimistic check for stale work.** The sync does its slow part (the
  GitHub requests) without holding anything, and before writing compares
  what it started with (which stored token, which start time) against
  what is there now. If it was overtaken it throws its result away.
- **Row locks**: `FOR NO KEY UPDATE` on the user row (strong enough for
  ordinary columns, does not block inserting a session that points at
  the user), `FOR UPDATE` on the token row, `FOR SHARE` on installations
  during a sync (many syncs at once, but not together with a webhook that
  changes the installation).
- **READ COMMITTED and re-checked conditions.** A `DELETE ... WHERE` that
  has to wait for a row lock evaluates its condition again on the new
  version of the row. The dispatcher's delete therefore looks at the
  row's own `synced_at`, not at a subquery from an older snapshot.
- **Outbox-style trigger.** "This user needs a sync" is a column in
  PostgreSQL. The Redis job is only a pointer; if Redis loses it, the
  dispatcher queues it again within a minute.
- **Request budget.** One sync may cost at most 40 requests and 90
  seconds, shared by all its listings. It bounds what one very large
  account can take from GitHub's rate limit and from the worker.
- **A check at the point of use.** "Is this user due?" is asked by the
  dispatcher when it queues and again by the job when it starts. Time
  passes between the two, and only the second answer is current.

### Decisions

- **Only users with a live session are synced periodically.** Nobody is
  looking at the others; their next sign-in syncs them.
- **15 minutes between syncs, 45 minutes maximum age.** One failed sync
  (or two) costs nobody their access; a longer outage does.
- **Revocation ends all sessions too**, not only tokens and rows: a
  signed-in user without any way to check their access is of no use.
- **The refresh lock is a PostgreSQL row lock, held during the one
  GitHub request.** No Redis lock: it would need an expiry, and an
  expired lock during a slow request is exactly the double refresh it
  was meant to prevent.
- **`/me` shows the time of the sync, not the repositories.** The
  repository list is Phase 2.4, behind `require_repo_access`.
- **No `member` webhook.** A collaborator change is picked up by the
  next sync.
- **A sign-in does not cancel a waiting time.** After a rate limit the
  user waits for the time GitHub asked for, however often they sign in.
- **`access-check --sync` does not ask whether the user is due**: the
  developer said "now".
- **Rejected: asking GitHub on every request** ("does this user have
  access to this repository right now?"). It is always current, but it
  adds a GitHub round trip to every API call, spends the user's rate
  limit with every page view, and makes the whole dashboard fail when
  GitHub is slow. A copy with a hard expiry keeps requests fast and still
  fails closed.

Known limits:

- A collaborator removed at GitHub keeps their rows until the next sync:
  up to 15 minutes, up to 45 when GitHub cannot be reached.
- After an installation event only the sender is synced at once.
- A user with more repositories than fit in the request budget gets no
  access (and a log line `access_sync_failed result=too_large`).
- If the worker dies between GitHub issuing a new pair and the commit,
  the stored refresh token is used up: that user signs in again.
- `bad_refresh_token` as the name of the dead-token error is not stated
  in GitHub's documentation and was not seen live. If the name were
  different, a dead token would be treated as "try later": nothing is
  deleted and the rows expire after 45 minutes. It fails closed either
  way.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe db-upgrade                # 0003 -> 0004
uv run poe db-current                # 0004 (head)
uv run poe dev                       # terminal 1: the API
uv run poe worker                    # terminal 2: 5 functions, 3 cron jobs

# Terminal 3, inside frontend/:
npm.cmd run dev
# Browser: http://127.0.0.1:5174/auth/github/login

uv run poe access-check                                 # ids, times, counts
uv run poe access-check --record-installations <user id>   # development aid
uv run poe access-check --sync <user id>                # asks the real GitHub
uv run poe access-check --refresh <user id>             # real refresh
uv run poe access-check --revoke-event <GitHub user id> # signed synthetic event

uv run poe test-up
uv run pytest tests/test_access_sync.py tests/test_user_tokens.py -v
uv run pytest tests/test_access_revocation.py tests/test_access_flow.py -v
uv run poe test-down
```

### Interview Q&A

**Q: Where does CodeSage get a user's repository permissions from, and
what happens when GitHub is down?**
A: From GitHub, with the user's own token. A worker job lists the
installations the user can reach and the repositories of each one; every
repository comes with permission flags, and I store the highest one. I
never work out a permission myself. Each row carries the start time of
the sync that wrote it, and the query that decides access only accepts
rows from the user's last complete sync, and only while that sync is
younger than 45 minutes. When GitHub is down the sync fails, stores
nothing and tries again later; the old answer keeps counting for a
while and then stops. So an outage can cost users their access for a
time, but it can never let a removed collaborator keep theirs.

**Q: GitHub refresh tokens are single-use. How do you refresh safely
when several workers may need the token at the same moment?**
A: The usual case takes no lock: read the stored token, see that it is
valid for more than five minutes, use it. If it is about to expire, the
job opens a transaction, locks the user's row and the token row, and
looks again, because another job may have refreshed while this one
waited for the lock. Only then does it send the one request to GitHub
and store the new pair in the same transaction. The second job wakes up,
finds a fresh token and never calls GitHub. I never retry that request:
if GitHub did process it and only the answer was lost, a retry would
send a used token. I have a test with many callers at once where the
fake GitHub records every refresh token it sees: each is sent exactly
once.

**Q: A sync runs for a few seconds. What if the user's access is revoked
while it runs? Can the old job write the rows back?**
A: No. The sync remembers two things from its start: the time, and which
stored token it used. It asks GitHub without holding any lock. Before
writing it locks the user and the tokens and compares: if the tokens are
gone (revoked) or are different ones (the user signed in again, or a
refresh happened), or if a sync that started later has already been
stored, it throws its answer away. Installations are locked in share
mode while rows are written, so a webhook that suspends or uninstalls
runs either completely before, and the sync sees it, or completely
after, and then it deletes what the sync wrote. I test these with a hook
that makes the revocation happen in the middle of a sync, and with real
concurrent transactions.

### Gotchas

- A check made when a job is QUEUED is old when the job STARTS. The
  dispatcher's "due" list and the job's own start are separate moments;
  the job has to look again.
- A test that passes alone and fails in the full run is not "flaky"
  until proven so. Here it was a real race that only the slower full run
  made visible.
- arq refuses to queue a job whose id is still queued or running, and
  accepts it again the moment the first one has finished. A job id
  de-duplicates in time, it does not say "this work is still needed".
- A mutation that survives often points at a second line of defence.
  The first line (a webhook handler that deletes rows) hides the second
  (a condition in the query). Test the second with a state the first
  would never leave behind.
- GitHub reports a refused refresh with HTTP 200 and an `error` field,
  like a refused code exchange.
- GitHub's rate limit arrives as 403 or 429. A 403 with
  `x-ratelimit-remaining: 0` or `retry-after` is a rate limit, not "this
  user may not see this". The library tells them apart; the order of the
  checks in our translation matters.
- `per_page` is at most 100. A listing ends on a short page or when the
  announced `total_count` is reached; fewer unique items than announced
  is an incomplete listing and is refused.
- GitHub's permission flags are `admin`, `maintain`, `push`, `triage`,
  `pull`. `push` is write, `pull` is read. Older answers carry three of
  the five. A flag must be a real boolean: `"admin": "yes"` is refused.
- With automatic retries on, an HTTP library may sleep for as long as a
  `Retry-After` header says, inside your worker job.
- A log field named `...token...` or `...session...` is blanked by the
  log filter. Counts get names like `logins_ended` and
  `had_stored_grant` so that they stay readable.
- `ON DELETE CASCADE` from `repo_access` to `users` and `repositories`
  works as expected; `repositories` to `installations` does not cascade,
  so an installation with repositories cannot be deleted by accident.
- A check that edits source files must be able to put them back even
  when it is stopped from outside: keep a copy and compare hashes
  afterwards, do not rely on `finally`.
- poe passes extra arguments on to a `cmd` task:
  `uv run poe access-check --sync 1` works; `uv run poe -d <task>` shows
  the command without running it.

## 2026-12-25 - Phase 2.4: require_repo_access, tenant-scoped reads, administrators

### Built

A signed-in user can now read repositories through the API, and only
their own. An administrator can read across accounts, and every such
request leaves a record.

- **`require_repo_access(session, user, repo_id, min_permission)`**: the
  one way for a user's request to get at a repository. It returns a
  `RepoGrant` or raises 404. Unknown id, somebody else's repository,
  access too old, repository removed, installation suspended or
  uninstalled, permission too low: the caller sees the same 404 for all.
- **Four contexts** for the data-access layer: `SystemContext` (the
  system acts), `UserContext` (says who, proves nothing), `RepoGrant`
  (this user, this repository, this permission, this transaction) and
  `AdminContext` (the admin check was made). The last two are sealed:
  only the function that makes the check can create them.
- **Tenant-scoped reads** (`repositories/tenant.py`): `get_repository`
  takes a grant and no id; `list_repositories` takes a `UserContext` and
  returns that user's rows only. There is no function that takes a bare
  repository id for a user.
- **Race protection**: the check locks the user's access row
  (`SELECT ... FOR SHARE`), then looks, then issues the grant. Whoever
  wants to take the access away has to wait for the reading transaction.
- **`Permission`**: an enum of GitHub's five roles with an order
  (read < triage < write < maintain < admin).
- **Administrators**: the setting `ADMIN_GITHUB_IDS` (numeric GitHub user
  ids, at most 20) and nothing else. One dependency (`get_admin`) guards
  the whole `/admin` router and writes the audit row.
- **`audit_log`** (migration `0005`): who, what (a fixed action name),
  method, route template, request id, time. Append-only: a trigger
  refuses `UPDATE` and `DELETE`.
- **Routes**: `GET /api/v1/repos`, `GET /api/v1/repos/{repo_id}`,
  `GET /api/v1/admin/audit-log`, `GET /api/v1/admin/repositories`.
  `GET /api/v1/me` has a fifth field, `is_admin`.
- **Every answer under `/api/` is `Cache-Control: no-store`** unless a
  route sets something else. Set in the middleware.
- No new dependency.

Changed against the plan:

- **Lock, then look: two statements, not one joined locking query.** See
  "what the checks found".
- `require_repo_access` is a method of `RepoAuthorizer` and takes the
  session as its first argument: the grant has to be tied to the
  caller's transaction.
- A visitor gets 404 on `/admin`, not 401, and a hidden catch-all route
  answers every other address and method under `/admin`. Without it a
  wrong method on a real address was answered with 405 before any check.
- The admin 404 is the framework's own 404 (`"Not Found"`), so it cannot
  be told from an address that does not exist by its text either.
- Module names: `repositories/tenant.py` (user queries),
  `repositories/admin.py` (admin queries), `services/repo_authz.py`,
  `services/paging.py`, `api/paths.py`.

Result of the checks: ruff clean, mypy --strict clean (179 files),
**2,549 tests pass** (538 more than after Phase 2.3; 2 POSIX-only tests
run in CI), measured coverage **98.77%** (4903 statements, 43 missed;
880 branches), every new module at 100%, all hooks pass, frontend lint,
test and build pass. A mutation check broke 115 rules on purpose, one at
a time (each condition of the access query, the lock, the user filter,
the rank comparison, the seals, the transaction binding, the admin
check, the audit write and its failure handling, the catch-all, the
trigger, the settings validation, the paging limits): all 115 were
caught in the end, and all 107 source files were byte-identical
afterwards. The real API was run as a process with dummy settings
against the test containers (35 checks; no request to GitHub), including
a request that visibly waited for an uncommitted revocation. Manually
verified: own repositories, a foreign id (404), the admin routes with
and without the setting, the audit log, and the answers without a
session.

What the checks found:

- **One joined locking query refuses a user who did nothing wrong.**
  First design: one `SELECT ... FOR SHARE OF repo_access` joined with
  `users`, `repositories` and `installations`. When that statement has
  to wait for a sync to commit, PostgreSQL re-checks the row it waited
  for in its NEW version, but the joined `users` row in the OLD one.
  The new access row (`synced_at` = new time) is compared with the old
  `access_synced_at`, they differ, and the user is refused although the
  sync just confirmed the access. Fixed by locking in one statement and
  checking in a second one, which starts with a fresh snapshot. A test
  runs exactly this case.
- **Refusals were not marked `no-store`.** A header set on the
  `Response` object a route receives is lost when the route raises. The
  404 and 401 answers went out without it. Fixed with a default in the
  middleware for every path under `/api/`.
- **405 gave the admin addresses away.** The framework answers a wrong
  method before any dependency runs. `POST /api/v1/admin/audit-log`
  said "method not allowed" to everybody, which says "this exists".
- **The recorded route had no `/api/v1`.** This FastAPI version resolves
  included routers lazily, and `route.path` is the path inside the
  router. The dependency now puts the prefix in front if it is missing.
- **One mutation survived the first pass**: removing the SQL `LIMIT`.
  The service cut the list afterwards, so the page looked right while
  the database returned every row. Two tests now call the three
  queries directly and count.
- A stress test of mine was wrong, not the code: it demanded that a sync
  succeeds while a concurrent revocation correctly made it stale.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/auth/permissions.py` | `Permission` (five roles, `.rank`, `parse`), `allows(held, needed)`. |
| `backend/src/app/repositories/context.py` | The four contexts, `issue_repo_grant`, `issue_admin_context`, `require_user`, `require_grant`, `require_admin`, `StaleGrantError`. |
| `backend/src/app/repositories/tenant.py` | `authorize_repository` (lock, look, issue), `get_repository`, `list_repositories`, `access_synced_at`, `Denial`, `VisibleRepository`. |
| `backend/src/app/repositories/repo_access.py` | `effective_rows(user_id, fresh_after)`: THE definition of access as one `Select`; `effective_access` builds on it. |
| `backend/src/app/repositories/audit_log.py` | `add_entry` (actor taken from the `AdminContext`), `list_entries`. |
| `backend/src/app/repositories/admin.py` | `list_all_repositories`: columns named one by one from `repositories` and `installations` only. |
| `backend/src/app/models/audit_log.py`, `migrations/versions/0005_audit_log.py` | The table, two check constraints, one index, the function and trigger that refuse changes. |
| `backend/src/app/services/repo_authz.py` | `RepoAuthorizer.require_repo_access`: 404 for every refusal, the reason in the log. |
| `backend/src/app/services/repositories.py` | `RepositoryService.list_for`, `get_for` (check and read in one transaction). |
| `backend/src/app/services/admin.py` | `AdminService`: `is_admin`, `authorize` (check, record, then continue), `audit_entries`, `repositories`. |
| `backend/src/app/services/paging.py` | `MAX_PAGE_SIZE`, `rows_to_fetch` (one more than a page), `split_page`. |
| `backend/src/app/api/deps.py` | `get_admin` (the one gate), `get_repository_service`, `get_admin_service`. |
| `backend/src/app/api/routes/repos.py`, `admin.py`, `me.py` | The four routes, the catch-all, `is_admin`. |
| `backend/src/app/api/middleware.py`, `api/paths.py` | `no-store` by default under `/api/`; the two path prefixes in one place. |
| `backend/src/app/core/config.py`, `main.py` | `ADMIN_GITHUB_IDS` and its validation, `admin_ids()`; the two services; `admins_configured` in the start-up log (a count, not the ids). |
| `.env.example`, `README.md` | The setting; the routes, the rule, the known limits. |
| `backend/tests/support/authz.py` | `Tenants`, `two_tenants` (two users, two installations, three repositories), `build_api`. |
| `backend/tests/test_permissions.py`, `test_repo_context.py` | The roles; who can and cannot obtain each context. |
| `backend/tests/test_repo_authz.py` | The rules, the permission matrix (25 combinations), stale grants, and the races with real concurrent transactions. |
| `backend/tests/test_repos_api.py`, `test_admin_api.py`, `test_audit_log.py` | The routes; admin access and its record; audit-write failures; the trigger and the constraints. |
| `backend/tests/test_authz_setup.py` | The setting, and rules about the code itself (who may build which context, which module may use which query). |

### How it works

```text
GET /api/v1/repos/17  (cookie)
  |
  get_current_user ----------------> 401 without a valid session
  |
  RepositoryService.get_for(user, 17)      ONE transaction:
  |
  |  require_repo_access(session, user, 17, READ)
  |    1. SELECT repository_id FROM repo_access
  |         WHERE user_id = :me AND repository_id = 17  FOR SHARE
  |         no row ------------------------------> 404 (no_access_row)
  |    2. effective_rows(me, now - 45 min) for repository 17
  |         nothing counts ----------------------> 404 (not_effective)
  |    3. issue_repo_grant: held >= needed ?
  |         no ----------------------------------> 404 (permission_too_low)
  |         yes -> RepoGrant(user, repository, held, transaction)
  |
  |  tenant.get_repository(session, grant)
  |    require_grant: is this the grant's own transaction?
  |    the access conditions again, in the statement that reads
  |
  commit -> the row lock is released -> 200, six fields, no-store
```

**The grant is the argument.** `get_repository` has no `repository_id`
parameter. A route that wants a repository has nothing to pass except a
grant, and a grant comes from the check only. "Forgot the check" is no
longer something that compiles.

**The grant is bound to its transaction.** It holds the SQLAlchemy
transaction object it was issued in. `require_grant` compares it with
the session's current transaction; a grant kept for later, or used on
another session, raises `StaleGrantError`. The row lock that makes the
grant true ends with the transaction, so the grant ends there too.

**Who waits for whom.** The reader holds `FOR SHARE` on its
`repo_access` row. A revocation, an uninstall, a suspend, a "repository
removed" event and a sync all delete or rewrite that row and so wait
for the reader. Two readers do not wait for each other. The reader
takes one lock and then waits for nothing, so it cannot be part of a
deadlock.

```text
any request under /api/v1/admin/...
  |
  get_admin (router-level dependency, once per request)
  |  AdminService.authorize(user or None, action = route name,
  |                         method, route template, request id)
  |    1. github_user_id in ADMIN_GITHUB_IDS ?   no -> log, 404
  |    2. one audit_log row, own transaction, committed
  |         cannot be written -> log, 503, the route never runs
  |    3. AdminContext
  |
  the route: audit_entries(admin, ...) / repositories(admin, ...)
```

**What is recorded comes from the route, not from the request**: the
route's `name` (`admin.audit_log.read`) and its path template. The
address that was typed, with its query string, is not stored.

### Key concepts

- **Time of check to time of use (TOCTOU).** "May this user?" and "read
  it" are two moments. If access can be taken away between them, the
  check was worthless. Two answers, both used here: hold a lock from
  the check to the use, and repeat the conditions inside the statement
  that reads.
- **Capability object.** A `RepoGrant` is a value that can only exist if
  the check passed, and functions demand it as a parameter. The type
  checker then enforces "no read without a check" at every call site.
- **Sealed constructors.** `RepoGrant(...)` needs a private marker
  object that only the issuing function passes. `InitVar` keeps the
  marker out of the stored fields; `dataclasses.replace` cannot copy a
  grant with other values because it cannot supply the marker. Python
  cannot make this airtight, so guard tests cover the rest: who imports
  the issuers, where a `SystemContext` is built.
- **`FOR SHARE` versus `FOR KEY SHARE`.** Key share only blocks deleting
  the row and changing its key. An `UPDATE` of `permission` would pass.
  Plain share blocks every change, which is what "the permission cannot
  be lowered under a running request" needs.
- **READ COMMITTED: a new snapshot per statement.** The second statement
  of the check starts after the lock is held and sees everything that
  committed until then.
- **404, not 403.** 403 says "this exists, but not for you". A caller
  could walk through the ids and learn which repositories exist.
- **Keyset paging.** "Rows with an id greater than the last one I saw"
  instead of `OFFSET`. Nothing is skipped or repeated when rows come
  and go between two pages, and the database does not have to count
  past the earlier pages. One extra row is fetched to know whether
  there is a next page.
- **Audit before action, in its own transaction.** The record must not
  depend on the action succeeding (a failed attempt is worth recording)
  and the action must not happen without the record.
- **Append-only by trigger.** A `BEFORE UPDATE OR DELETE ... FOR EACH
  ROW` trigger raises an error. The application has no code path that
  changes a row, and now a mistake or a hand-typed statement cannot do
  it either.
- **Identity is the GitHub id.** The admin list holds GitHub user ids.
  CodeSage's own user ids are a different number space; a test lists a
  user's internal id in the setting and that user is still refused.

### Decisions

- **Everything not visible is 404**, including a permission that is too
  low. A value that is not a number keeps its 422 (it says nothing about
  any repository).
- **Denied admin attempts go to the application log, not the table.**
  The table records what administrators did; anybody could fill it by
  calling `/admin` in a loop.
- **No audit, no action (503).** Failing closed costs an administrator a
  retry; failing open would leave actions without a trace.
- **Admins from the setting only, read once at start-up.** Changing who
  is an admin needs a restart, and that is wanted: no request can do it.
- **`/me` tells the frontend `is_admin`** so it can show or hide a menu.
  It grants nothing; the check is made again on every admin request.
- **`no-store` for the whole API by default.** The alternative, each
  route remembering it, had already failed once for the error answers.
- **The start-up log says how many admins are configured, not who.**
- **Rejected: check in one transaction, read in another** (a FastAPI
  dependency that returns "allowed", then the service reads). It is the
  shortest code, and it is the race: access revoked between the two
  would still be served. Also rejected: `SERIALIZABLE` transactions for
  every read. They would make the pair consistent too, but every
  request would have to be ready to retry after a serialization
  failure, for a problem one row lock solves.

Known limits:

- Between "no row" and "a row that does not count" a refusal differs by
  one query. Both concern the caller's own access rows; a foreign
  repository and a missing one take the same path.
- A signed-in user's `POST` without the CSRF header gets 403, also
  under `/admin`: the CSRF check runs before the admin check.
- `TRUNCATE` and `DROP` are not covered by the trigger. The table's
  owner can always remove it; the trigger guards against the
  application and against mistakes.
- Refused admin attempts are in the application log only.
- A repository that moves to another installation during a request is
  answered with 404 once, although the user may still have access
  after the next sync.
- The routes are still local-only (same gate as sign-in).

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe access-check              # shows "user N (GitHub id ...)"
# Put that number into .env yourself:  ADMIN_GITHUB_IDS=<GitHub id>
uv run poe db-upgrade                # 0004 -> 0005
uv run poe db-current                # 0005 (head)
uv run poe dev                       # app_started ... admins_configured=1
uv run poe worker

# Second terminal, inside frontend/:
npm.cmd run dev
# Browser, after http://127.0.0.1:5174/auth/github/login :
#   /api/v1/me                    "is_admin": true
#   /api/v1/repos                 own repositories, "access_is_fresh": true
#   /api/v1/repos/<id>            six fields
#   /api/v1/repos/999999          404
#   /api/v1/admin/repositories    every repository
#   /api/v1/admin/audit-log       newest first
# Private window: /api/v1/repos -> 401, /api/v1/admin/audit-log -> 404

# Append-only (use the values of your own .env for user and database):
docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "DELETE FROM audit_log;"
# ERROR:  audit_log is append-only

uv run poe test-up
uv run pytest tests/test_repo_authz.py tests/test_repo_context.py -v
uv run pytest tests/test_admin_api.py tests/test_audit_log.py -v
uv run poe test-down
```

### Interview Q&A

**Q: A request checks "may this user read this repository" and then
reads it. What if the access is revoked in between?**
A: It cannot be, because the check takes a lock. The first statement of
the check is `SELECT ... FOR SHARE` on the user's access row. Everything
that takes access away, a revocation, an uninstall, a sync that drops or
lowers the row, has to delete or update exactly that row, so it waits
until my transaction ends. Then a second statement checks the
conditions with a fresh snapshot, and only then a grant object is
created. The read takes the grant, not an id, repeats the access
conditions in its own SQL, and refuses a grant from another
transaction. I first wrote it as one joined locking query and a test
showed a false refusal: after waiting, PostgreSQL re-checks only the
locked row in its new version and takes the joined tables from the old
snapshot. Two statements fix that.

**Q: How do you make sure that a route added next month does not forget
the permission check?**
A: By making the check the only way to get the argument. The functions
that read a repository for a user take a `RepoGrant`, and a grant can
only be created by the function that performs the check; its
constructor refuses everybody else. So a new route cannot call the read
with a bare id, mypy rejects it. For what types cannot express there
are tests about the code itself: routes may not import the data layer,
only services may hold a `SystemContext` and only as a named constant,
every data-access function calls its `require_...` first, and every
`/admin` route carries the one admin dependency. And refusals are
always 404, so nobody can use the API to find out which ids exist.

**Q: How is administrator access controlled and recorded?**
A: An administrator is a signed-in user whose GitHub user id is in the
setting `ADMIN_GITHUB_IDS`. There is no admin column and no route that
changes it, so nothing a request carries can make an admin. One
dependency on the router guards all admin routes. It writes one row to
`audit_log` in its own committed transaction before the route runs: the
actor, a fixed action name taken from the route, the method, the route
template and the request id. If that write fails the answer is 503 and
the route never runs. The table is append-only at database level, a
trigger refuses `UPDATE` and `DELETE`. Everybody else gets a 404 that is
word for word the framework's 404, for every address and method under
`/admin`, and the admin answers are built from named columns of two
tables, so no token, session or key can appear in them.

### Gotchas

- A header set on the `Response` a route gets injected is thrown away
  when the route raises. Anything that must be on error answers too
  belongs in a middleware or an exception handler.
- The framework answers 405 for a wrong method BEFORE any dependency
  runs. A protected address that must stay hidden needs a route for
  every method.
- FastAPI's `@router.get` does not add `HEAD` (Starlette's own `Route`
  does). `HEAD` on a GET route is a different route match.
- `route.path` is not guaranteed to contain the prefix of
  `include_router`. Do not store it without checking.
- A locking `SELECT` with joins, after waiting, re-evaluates only the
  locked row in its new version. Conditions that compare it with a
  joined table can turn false for a row that is fine.
- `True` is an `int` in Python: `True in {1}` is true. An id check that
  uses `isinstance(value, int)` lets a boolean pass as id 1.
- `isinstance` accepts subclasses, and a subclass can override anything.
  Where an object is a proof, compare with `type(x) is`.
- `def f[T](...)` is Python 3.12 syntax. The project is on 3.11:
  `TypeVar`.
- In SQLAlchemy 2.1 a multi-column `Select` is typed
  `Select[*tuple[Any, ...]]`.
- A rolled-back test does not reset an identity sequence. Never assume
  "the first row has id 1"; ask for the id.
- A service that cuts a list down after the query hides a missing
  `LIMIT`. Test the query itself, with more rows than the limit.
- Tests that build the app without its lifespan have to put every
  service a route depends on onto `app.state` themselves. A new
  dependency in an old route (`is_admin` in `/me`) breaks them all.
- A row-level trigger does not fire for `TRUNCATE`.

## 2026-12-27 - Phase 2.5: tenant isolation test suite

### Built

One suite that asks a single question of the whole API: can anybody ever
see or change something that is not theirs? It is 154 tests in five
files, and it is written so that a route added later cannot stay outside
it.

- **A world** (`tests/support/isolation.py`): two installations (acme,
  globex), five repositories, four signed-in people and a visitor.
  alice owns acme's repositories; bob owns globex's and has `read` on
  one of alice's (the shared repository, where alice is `admin`); carol
  has access to nothing; dana is the administrator and has no
  repository. Every name is a marker that occurs nowhere else
  (`atlas-REPO-17c4`), so "does this answer show something foreign" is a
  text search.
- **Built through the real code**: installations by signed webhook
  payloads through the real handlers, sign-ins by the real
  `LoginRecorder`, access rows by the real sync against a stand-in
  GitHub. Sessions are real rows, looked up by the real session service
  from a real cookie.
- **A model** (`Model`): a few dictionaries in plain Python that say what
  each person should see. Every event (a sync, a suspension, a moved
  repository, a revocation, time passing) is applied twice: to the
  database through the real code, and to the model.
- **A route table** (`ROUTES`): one rule per address and method, with a
  kind (`PUBLIC`, `SIGN_IN`, `WEBHOOK`, `SESSION`, `REPOSITORY`, `ADMIN`)
  and, for a repository route, the permission it needs. A route the app
  serves without a rule fails the suite; so does a rule without a route.
- **`world.problems()`**: every actor asks every address; status, body
  and headers are compared with the model, and every answer is searched
  for every marker the actor must not see. It returns a list of
  sentences; the tests assert that the list is empty.
- **`world.stored_problems()`**: the `repo_access` table itself against
  the model, row by row.
- **Five test files**: `test_isolation_setup.py` (the table is complete,
  the model is right, the suite is deterministic; needs no database),
  `test_isolation_matrix.py` (everybody against everything),
  `test_isolation_sessions.py` (session swapping),
  `test_isolation_lifecycle.py` (access changes, rows left behind,
  seeded random walks), `test_isolation_leaks.py` (logs, SQL, caches,
  requests at the same time).
- **`uv run poe test-isolation`** runs only this suite.
- **One source fix** (see "what the suite found"). No new dependency.

What the user's requirements map to:

| Requirement | Where |
|-------------|-------|
| Unauthorized reads | matrix: every repository route x every actor x every repository; 22 spellings of a foreign id; GitHub ids; a foreign id as paging cursor |
| Unauthorized writes | matrix: POST, PUT, PATCH, DELETE on every address as every actor, with and without the actor's own CSRF token; the tables are compared before and after |
| Privilege escalation | matrix: 14 ways of claiming to be the administrator (parameters, headers, a bearer token); 4 people x 5 repositories x 5 permission levels; an admin sees no more repositories as a user |
| Shared repository | matrix: each user gets their own role, in the item and in the list; one role changes, the other does not; the other user's role appears nowhere in the answer |
| Session swapping | sessions: somebody else's CSRF token, two cookies at once, damaged and assembled tokens, a token offered anywhere but in the cookie, a sign-in in a browser that holds another person's session, a sign-in started in one browser and finished in another |
| Concurrent requests | leaks: 300 mixed requests of five actors, twenty at a time on separate connections; a role that changes six times while everybody asks; a revocation in the middle of everybody's requests |
| Deterministic | setup: no system clock, no `uuid`, no `secrets`, only seeded generators (checked by reading the test code); same seed, same walk; the suite was run twice, forwards and in reverse file order, with identical results |

Changed against the plan:

- **The random walk is 10 seeds x 12 events**, not about 20 x 15. Every
  step asks 55 requests, and one request costs about 10 ms in the
  test client on this machine. With 20 seeds the file took 158 seconds.
  The suite now takes a little over two minutes. Decided to keep it at
  ten.
- **`stored_problems()`, the "row left behind" tests and the
  interruptible stand-in GitHub** were not in the plan. The mutation
  check asked for them.
- The SQL check needed no exemption list: it looks at statements that
  touch `repositories` or `repo_access` during a user's request, and
  the session lookup touches neither.

Result of the checks: ruff clean, mypy --strict clean (185 files),
**2,704 tests pass** (155 more than after Phase 2.4; 2 POSIX-only tests
run in CI), measured coverage **98.79%** (4903 statements, 43 missed;
880 branches), all hooks pass, frontend lint, test and build pass. A
mutation check broke isolation in 51 ways, one at a time, and ran **only
the isolation suite** against each: 50 were caught by it, the 51st is a
guard that cannot be reached from outside and is caught by a Phase 2.4
unit test. All 107 source files were byte-identical afterwards. The real
API was run as a process with dummy settings against the test containers
(38 checks; no request to GitHub). Manually verified: the isolation
suite, the full suite with coverage, lint, and that the test containers
are gone afterwards.

What the suite found:

- **In the source, one bug: an administrator's `HEAD` or `OPTIONS` under
  `/admin` was answered with 503.** The hidden catch-all route answers
  seven methods. The audit record accepted five (`_METHODS` in
  `services/admin.py`). For `HEAD` and `OPTIONS` the record was refused
  as invalid, and "no audit, no action" turned that into 503, while
  everybody else got 404. Nothing leaked, but an administrator could be
  told from a visitor by the status. Fixed by listing all seven methods;
  a test compares the two lists.
- **Nothing else in the source.** No request of any actor, in any of the
  states the suite reaches, showed or changed anything foreign.

What the mutation check found, in the suite:

- **Seven mutations survived the first pass.** Six were second lines of
  defence. Access is taken away by deleting rows, and the reading side
  also refuses rows that should not count. A suite that only sends
  events and asks the API can never tell whether the second line
  exists: the first one already did the work. Three kinds of test
  closed this:
  - *A row left behind*: the row is written into the table by hand
    (older than the latest sync, for a removed repository, under a
    suspended or uninstalled installation, naming another installation).
    The reading side has to refuse it alone.
  - *The table itself*: `stored_problems()` after every event of every
    walk. A sync that writes a row it should not write is noticed even
    though the reading side would have hidden it.
  - *An event in the middle of a sync*: the stand-in GitHub can let
    something happen after the sync asked and before it writes. An
    installation that is suspended or uninstalled exactly then gets no
    rows.
- **An uninstall hides its own condition.** It also marks every
  repository of the installation as removed, so "installation
  uninstalled" was never the condition that refused. One test un-marks
  the repository by hand; the uninstall alone has to be enough.
- **The seventh survivor** is the guard "the repository vanished between
  the check and the read" in `RepositoryService.get_for`. With the row
  lock in place no request can produce that state. It stays covered by
  the Phase 2.4 test that produces it with a patched function.
- **Two results said "timeout" and meant nothing.** The machine went to
  sleep during a run. Both mutations were run again: one was caught,
  the other had in truth survived and got its test.

### Files

| File | Purpose |
|------|---------|
| `backend/tests/support/isolation.py` | The names, `Model`, `Rule` and `ROUTES`, `served_routes`, `World` (events, `call`, `problems`, `stored_problems`, `leaks`, `watching`, `snapshot`), `InterruptibleGitHub`, `build_world`, the walk (`choose`, `apply`, `planned_walk`). |
| `backend/tests/conftest.py` | Fixtures `world` (one connection, rolled back) and `committed_world` (really commits, for the concurrency tests). |
| `backend/tests/test_isolation_setup.py` | Route table against the app (also in production settings), marker names, the model on its own, determinism, the method-list guard. No database. |
| `backend/tests/test_isolation_matrix.py` | The whole picture; the check notices what it should; every kind of route against every actor; the shared repository; writes; forged ids and identities. |
| `backend/tests/test_isolation_sessions.py` | One cookie, one person: CSRF of another session, two cookies, damaged tokens, sign-out, revocation, the session limit, the real sign-in flow in a foreign browser. |
| `backend/tests/test_isolation_lifecycle.py` | 20 fixed cases of access changing, 4 cases of a sync against a suspension, 6 cases of rows that should not be there, 10 seeded walks. |
| `backend/tests/test_isolation_leaks.py` | Logs, SQL statements, cache headers, three concurrency tests. |
| `backend/src/app/services/admin.py` | `_METHODS`: seven methods, the same as the catch-all route. |
| `backend/pyproject.toml`, `README.md` | The task `test-isolation`; a section about the suite and the rule "a new endpoint needs a line in `ROUTES`". |

### How it works

```text
        event                         event
  (sync, suspend, move,          applied to the
   revoke, wait, ...)              Model
        |                            |
   real handlers,               dictionaries:
   real sync, real              home, removed, suspended,
   session service              rows, synced_at, signed_in
        |                            |
   PostgreSQL (test)            model.visible(actor)
        |                            |
        +--- world.problems() -------+
             for every actor (4 people + a visitor):
               GET /me, /repos, /repos/{each of 5}, /repos/{missing},
               /admin/repositories, /admin/audit-log, an unknown address
             compare: status, body, Cache-Control
             search every answer for every marker that is not
             the actor's (names, logins, account names, tokens)
        |
        +--- world.stored_problems()
             SELECT ... FROM repo_access  ==  model.rows ?
```

**Why a model.** A test that says "bob gets 404 on A1" checks one cell.
The model says what every cell should be after any sequence of events,
so the same code checks 5 actors x 11 addresses after each of them. It
is also a second implementation of the access rules, written without
SQL: if the two disagree, one of them is wrong.

**Why the route table.** The matrix can only cover routes it knows. The
table is compared with what the app really serves: the OpenAPI paths,
the plain routes the framework adds, and the routes hidden from the
schema (found by walking the included routers). A new route without a
rule fails `test_isolation_setup.py` by name. The rule then decides
which tests the route is put through: a `REPOSITORY` rule is asked by
every actor for every repository with no further code.

**The walk.** `random.Random(seed)` picks 12 events from what is
possible in the current state (weights: sync 4, GitHub changes its mind
3, add 2, remove 2, wait 2, and so on; 4% uninstall). After each event:
`problems()` and `stored_problems()`. A failure prints the seed and the
events so far. `planned_walk(seed)` produces the same list without a
database, and the test compares the two, so a seed stands for one
sequence, today and in CI.

**Listening to SQL.** `world.watching()` records every statement the
engine sends (SQLAlchemy's `before_cursor_execute` event). During a
user's request, each statement that touches `repositories` or
`repo_access` must contain `repo_access.user_id = $N`, and the bound
value must be the asking user's id. A query without the filter can
return the right rows in a small test world by luck; this looks at the
question, not the answer.

**No clock, no chance.** Time is a `MovingClock` that every event moves
by one second and `wait` by minutes. Request ids are counted
(`iso-alice-000017`). The concurrency tests use `asyncio.gather` on
really separate connections, but they assert things that hold for every
interleaving ("each answer is its sender's"; "no 200 after the first
401"), never an order.

### Key concepts

- **Oracle (model-based testing).** A second, much simpler program that
  knows the right answer. The test compares the system with it after
  every step, instead of hand-writing the expected value per case.
- **Property instead of example.** "After any sequence of events, nobody
  sees more than the model allows" is a property. Fixed cases document
  the rules one by one; the walk looks for the sequence nobody thought
  of.
- **Seeded randomness.** A pseudo-random generator with a fixed seed is
  a fixed list. The value of randomness (unplanned sequences) stays,
  the cost (a failure that cannot be repeated) goes.
- **Canary values.** Names that exist only to be searched for. If
  `atlas-REPO-17c4` appears in bob's answer, a log line or an error, a
  leak is proven without knowing how it happened.
- **Defence in depth, and how to test it.** Two checks in a row hide
  each other from a black-box test: break one, the other still refuses.
  Each line has to be tested with the other one out of the way, here by
  writing the state the first line would have prevented.
- **Black box and white box.** The suite goes through HTTP on purpose,
  so it holds whatever the code inside looks like. Three things need a
  look inside and get one: the table, the SQL text, the log.
- **Indistinguishable refusals.** A 404 for "not yours" is compared byte
  for byte (minus the request id) with the 404 for "does not exist".
  Equal status is not enough if the words differ.
- **Completeness guard.** A test about the test suite: the list of
  things to check is itself checked against the system.
- **Mutation check as a measure of a suite.** Coverage says which lines
  ran. Breaking a rule on purpose says whether anything would notice.

### Decisions

- **Real sessions, real cookies.** A stand-in for "who is signed in"
  would have skipped the code that session swapping attacks.
- **An unclassified route fails the suite.** The alternative, a default
  kind, is exactly how a forgotten route stays untested.
- **A list of sentences, not asserts inside the check.** `problems()`
  reports everything that is wrong at once, and the tests can also
  assert that it DOES report a planted mistake.
- **The check is tested too.** Three tests plant a mistake (a smuggled
  row, a role that is too high, a missing row) and require the check to
  name it. A check that always returns an empty list would otherwise
  pass everything.
- **Cases that share a world run in one test.** The 22 spellings and the
  14 identity claims are loops with the case in the assert message. As
  separate tests each would build its own world.
- **Ten seeds.** See "changed against the plan".
- **The unreachable guard stays untested here.** Reaching it needs a
  patched function, which belongs in the unit tests, where it is.
- **Rejected: Hypothesis stateful testing.** It would shrink a failing
  sequence to its shortest form, which the seeded walk cannot. But it
  is a new dependency, its state machines are synchronous while every
  step here is `async` against a real database, and its examples vary
  from run to run unless pinned. Also rejected: a pytest marker for the
  suite. The files are named alike and a task runs them; a marker would
  be one more thing a new test can forget.

Known limits:

- The model and the code were written by the same person. A rule
  misunderstood in both is not found. The fixed cases state each rule
  in words for that reason.
- The walk does not shrink: a failure after 11 events is reported with
  all 11.
- The concurrency tests show that nothing is mixed up in the
  interleavings that happened, not in all possible ones.
- Markers find leaks of names, logins and tokens. A leak of something
  with no marker (a count, a timing) is not looked for.
- Routes of later phases are covered only as far as their rule in
  `ROUTES` says; a new KIND of route (for example one that takes a
  review id) needs its own tests.
- One request costs about 10 ms in the test client, so the suite takes
  about two minutes.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe test-up
uv run poe test-isolation            # 154 passed, about two minutes
uv run pytest tests/test_isolation_setup.py --no-cov -q    # needs no container

# One walk again, by its seed:
uv run pytest "tests/test_isolation_lifecycle.py::test_a_walk_of_random_events_never_shows_anybody_too_much[3]" --no-cov -q

uv run poe lint
uv run poe test-cov                  # 2704 passed, 2 skipped, 98.79%
uv run poe test-down

# The fix, in the browser (API restarted, signed in as the administrator),
# DevTools console on http://127.0.0.1:5174 :
#   fetch('/api/v1/admin/repositories', {method: 'HEAD'}).then(r => console.log(r.status))
#   -> 404 (before: 503); /api/v1/admin/audit-log shows the HEAD request
```

### Interview Q&A

**Q: How do you test that one user can never see another user's data?**
A: Not route by route. I built a small world with two installations,
a repository shared by two users with different roles, a user with
nothing, an administrator and a visitor, all through the real sign-in,
webhook and sync code. Next to it runs a model, a few dictionaries that
say what each person should see. One function lets every actor ask
every address and compares status, body and headers with the model, and
searches every answer for names that only exist to be searched for. A
table lists every route with its kind, and a test fails if the app
serves a route that is not in the table, so a new endpoint cannot stay
outside. On top there are ten seeded random walks of events, and after
every event everything is asked again.

**Q: Your random tests fail in CI. How do you find out why?**
A: They are not random in the sense that matters. The sequences come
from `random.Random(seed)` with ten fixed seeds, the clock is an object
the test moves, and request ids are counted. A test reads the suite's
own source and fails if it imports `time`, `uuid` or `secrets` or calls
`datetime.now`. So the failure message names the seed and the events so
far, and running that one test again gives the same failure on any
machine. I also ran the whole suite twice, the second time with the
files in reverse order, and compared the results.

**Q: You have 98% coverage. Why a mutation check as well?**
A: Coverage says a line ran, not that anything depends on it. I broke
isolation in 51 ways, one at a time, a user filter removed, a role
replaced by "admin", a session lookup that ignores "revoked", and ran
only the isolation suite. Seven survived at first, and they had
something in common: they were second lines of defence. Access is
removed by deleting rows, and the query also refuses rows that should
not count, so with one of the two broken the API still answered
correctly. Coverage was 100% on those lines. I added tests that put the
forbidden row into the table by hand, compare the table itself with the
model, and let a suspension arrive in the middle of a sync. The same
check found one real bug before that: an administrator's `HEAD`
request got 503 where everybody else got 404.

### Gotchas

- Two checks in a row hide each other. A mutation that survives is not
  always a missing test for the feature; it can be a missing test for
  the second line.
- An uninstall also marks the repositories as removed. To test
  "uninstalled" the other condition has to be taken away by hand.
- A sync checks its database twice (before listing, and under a lock
  when writing). The second check only matters if something changes in
  between, so only a hook in the middle of the stand-in GitHub reaches
  it.
- `httpx`: a cookie set on the client without a `domain` and the same
  cookie set by the server are two cookies; reading it raises
  `CookieConflict`. Set the domain, or send the `Cookie` header
  yourself.
- Two cookies with the same name in one request: the server reads the
  last one. The test pins that, and that every answer is then about
  that one person.
- `app.openapi()` does not list routes with `include_in_schema=False`,
  and this FastAPI version keeps included routers as objects of their
  own. To find every route, walk them.
- One world per parametrized case is expensive (installations, four
  sign-ins and four syncs each time). Loop inside one test when the cases do not change the
  world, and assert that the loop saw every kind of outcome so it
  cannot pass empty.
- A per-request cost of 10 ms is nothing until a test sends 6,600
  requests. Measure before choosing how many seeds.
- detect-secrets reads `globex-ACCOUNT-b2e9/atlas-REPO-17c4` as a
  high-entropy string. Build such expected values from the named
  constants instead of marking the line as allowed.
- A mutation run that ends in "timeout" proves nothing. If the machine
  slept or was short of memory, run it again.
- `asyncio.gather` on the rolled-back fixture is not concurrency: that
  fixture has one connection. Tests about "at the same time" need the
  fixture that really commits.
- A full run in the background can be stopped when memory is short. The
  run can be split by file name and the coverage data appended
  (`--cov-append`); the report at the end is the same.

## 2026-12-27 - Phase 2 recap

Phase 2 gave CodeSage users. A person can sign in with GitHub, CodeSage
remembers them, knows which repositories GitHub lets them see and with
which role, shows them exactly those, and forgets all of it the moment
GitHub says so. An administrator can look across accounts and leaves a
record every time. A test suite checks that no user can reach another
user's data. No review, no consent screen and no OpenAI call exists yet.

### Technologies and why

Each line: what it is, why it was chosen, how it works, what it connects
to.

**Signing in (2.1)**

- **GitHub App user authorization (OAuth authorization-code flow)**: the
  browser is sent to GitHub, the user agrees, GitHub sends the browser
  back with a one-time code, and the server exchanges the code for a
  user token. Chosen over a separate OAuth App because the user token of
  a GitHub App can only see what the App is installed on.
- **One-time state in Redis**: a random value stored for 10 minutes and
  read and deleted in one step. It proves that the callback belongs to a
  sign-in this server started, and it cannot be used twice.
- **A browser cookie bound to the state**: the callback must come from
  the browser that started the sign-in. A link sent to somebody else
  finishes nothing.
- **PKCE (S256)**: the server keeps a secret and sends GitHub only its
  hash; the exchange needs the secret. A stolen code is worthless.
- **Redirect validation**: `next` must be a path on this site. Encoded
  tricks, backslashes and control characters are refused, so sign-in
  cannot be used to send a user elsewhere.
- **githubkit's generic request function**: the token exchange and "who
  am I" go through the same client as everything else, without following
  redirects. `app/github/` stays the only code that talks to GitHub.
- **Vite dev proxy**: pages, API and sign-in share one address in
  development, as they will behind Caddy.

**Remembering a user (2.2)**

- **`users`, `user_credentials`, `sessions`** (migration `0003`): the
  account, the user's GitHub tokens, the login sessions.
- **Fernet (`cryptography`)**: authenticated symmetric encryption for
  the stored GitHub tokens. Each encrypted value names its user and its
  purpose inside, so a value copied to another row does not decrypt.
- **`MultiFernet` and a rotation command**: several keys, the first one
  encrypts, all decrypt. A key can be replaced without a moment in which
  tokens are unreadable.
- **Session tokens stored as SHA-256**: the cookie holds a random token,
  the database only its hash. A copy of the database signs nobody in.
  The token is random with full entropy, so a fast hash is enough (a
  password hash is for guessable input).
- **Session cookie**: `HttpOnly`, `SameSite=Lax`, `Secure` in
  production. Limits: 7 days at most, 24 hours idle, 10 sessions per
  user (the oldest ends). A sign-in ends the session the browser had
  before.
- **CSRF protection**: every changing request with a session needs a
  header whose value is an HMAC of the session token, and an `Origin`
  that matches. A foreign page can make the browser send the cookie; it
  cannot read `/me` to learn the header value.
- **One dependency turns a cookie into a user** (`get_optional_user`).
  The CSRF check sits in it, before anything else, so no route can
  forget it.

**Knowing what a user may see (2.3)**

- **`repo_access`** (migration `0004`): user, repository, the
  installation it was listed under, the role, the time of the sync that
  wrote the row.
- **The access sync** (an arq job per user): asks GitHub, with the
  user's own token, for their installations and the repositories of
  each, and replaces the user's rows in one transaction. A request
  budget and GitHub's own waiting time bound what one sync may ask.
- **Fail closed by time**: a row counts only while the user's last
  complete sync is younger than 45 minutes and only if that sync wrote
  it. If the worker stops, access runs out by itself.
- **Token refresh under a row lock**: one request renews an expiring
  token; two jobs cannot both spend the same refresh token.
- **Revocation**: when GitHub says the user took the authorization away,
  the tokens and access rows are deleted and every session of that user
  ends. Installation events delete the affected rows of all users in
  their own transaction.
- **Event clocks again**: a revocation older than the latest sign-in,
  and a sync that was overtaken, change nothing.

**Deciding and recording (2.4)**

- **`require_repo_access(session, user, repo_id, min_permission)`**: the
  one way from a user to a repository. It locks the user's access row
  (`SELECT ... FOR SHARE`), checks the conditions with a fresh snapshot
  and returns a `RepoGrant`, or raises 404 for every kind of refusal.
- **Capability objects**: `RepoGrant` and `AdminContext` can only be
  created by the function that makes the check, and the data-access
  functions demand them as parameters. `SystemContext` and `UserContext`
  complete the set. mypy then rejects a read without a check.
- **`Permission`**: GitHub's five roles with an order.
- **`ADMIN_GITHUB_IDS`**: administrators come from this setting only.
  One dependency guards the whole `/admin` router.
- **`audit_log`** (migration `0005`): one row per admin request, written
  and committed before the route runs; no row, no action (503). A
  trigger refuses `UPDATE` and `DELETE`.
- **`Cache-Control: no-store`** for every answer under `/api/`, set in
  the middleware so that error answers carry it too.
- **Keyset paging**: "rows after the last id I saw", with one extra row
  to know whether there is more.

**Proving it (2.5)**

- **A model-based isolation suite**: a world of users and tenants, a
  model that knows the right answers, a table of all routes, seeded
  random walks. Described in the entry above.
- **Mutation checks in every step** (59, 72, 110, 115 and 51 deliberate
  breaks): the measure of whether the tests would notice.
- **Real-process smoke tests**: the API and the worker started as
  processes with dummy settings against the test containers, with no
  route to GitHub.

### Architecture after this phase

```text
  Browser                                   GitHub
    |  cookie codesage_session                ^   |
    |  X-CSRF-Token on changes                |   | webhooks (signed):
    v                                         |   | installation events,
  api/routes                                  |   | authorization revoked
    auth  (login, callback, logout)           |   v
    me, repos, admin                    app/github/           api/routes/webhooks
    |                                   oauth, user_api             |
  api/deps                              (user token)                v
    get_optional_user  (cookie -> user, CSRF)   ^            services/webhook_processing
    get_current_user   (401)                    |              -> installations
    get_admin          (404, audit row, 503)    |              -> revocation
    |                                           |                   |
  services                                      |                   |
    login, accounts, sessions                   |                   |
    repo_authz --> RepoGrant                    |                   |
    repositories, admin                         |                   |
    access_sync, user_tokens, revocation -------+                   |
    |                                                               |
  repositories  (the only SQL)  <-----------------------------------+
    context: SystemContext, UserContext, RepoGrant, AdminContext
    tenant (user reads), admin (admin reads), repo_access,
    users, user_credentials, sessions, audit_log
    |
  PostgreSQL: users, user_credentials, sessions, repo_access, audit_log
              (+ installations, repositories, webhook_deliveries)
  Redis:      one-time sign-in state  (+ token cache, job queue)

  jobs/worker:  access sync per user, dispatcher every minute,
                session clean-up every hour  (+ webhook jobs, recovery)
```

- **Layers** are unchanged and still enforced by tests: `api ->
  services -> repositories -> models`. Routes import no data layer.
  Only repositories build SQL. Every service method opens its own
  transaction.
- **One place per question.** Who is this request: `get_optional_user`.
  May this user read this repository: `require_repo_access`. Is this an
  administrator: `get_admin`. What counts as access: one query,
  `effective_rows`.
- **What lives where**: PostgreSQL holds accounts, encrypted tokens,
  session hashes, access rows and the audit log. Redis holds the
  sign-in state for at most 10 minutes. The browser holds a session
  token and nothing else.
- **Routes**: `/auth/github/login`, `/auth/github/callback`,
  `/auth/logout`, `/api/v1/me`, `/api/v1/repos`, `/api/v1/repos/{id}`,
  `/api/v1/admin/audit-log`, `/api/v1/admin/repositories`.
- **Commands added**: `new-encryption-key`, `rotate-encryption-keys`,
  `access-check`, `test-isolation`.

Life of one request: the browser sends `GET /api/v1/repos/17` with its
cookie -> the cookie's hash is looked up, not revoked, not expired, not
idle -> one transaction locks this user's access row for repository 17,
checks that it is fresh, written by the latest sync, that the
repository is not removed and its installation is active, and that the
role is high enough -> the read takes the grant, repeats the conditions
and returns six fields -> `no-store`. Anything else is 404, in the same
words as a repository that does not exist.

### Security notes

- **Sign-in cannot be replayed or redirected.** State is single-use and
  expires, is bound to the browser, the code is bound to a secret
  (PKCE), and `next` cannot leave the site. Failures end on one of four
  fixed words.
- **No secret leaves the server.** GitHub tokens are encrypted at rest
  and never returned by an API, logged or sent to the frontend. The
  session token exists in the cookie and as a hash. Authorization
  codes, state values, CSRF tokens and keys are never logged; the log
  filter blanks fields with such names as a second line.
- **A session is a row that can be ended.** Logout, the session limit, a
  new sign-in in the same browser and a revocation all end sessions on
  the server; a stolen cookie stops working at that moment.
- **Changing requests need proof of origin.** The CSRF header and the
  `Origin` check run before anything else, in the one place every
  request passes.
- **Access is what GitHub said recently.** Not what it said at sign-in.
  At most 45 minutes after the last complete sync a row is worth
  nothing, and uninstall, suspension, removal and revocation take
  effect at once.
- **Every refusal is 404.** Not yours, removed, too old, role too low,
  not an administrator: the answer is the one for "does not exist",
  byte for byte. Nobody can use the API to learn which ids exist.
- **No check-then-use gap.** The access check holds a row lock until the
  read is done, and the read repeats the conditions.
- **A user cannot become the system or an administrator.** The contexts
  that allow more are sealed; tests read the code for who builds them.
  Administrators come from a setting that no request can change, and
  identity is the numeric GitHub id, never a name.
- **Administrator access leaves a trace and exposes no secret.** One
  audit row per request, before the action, append-only. Admin answers
  are built from named columns of two tables.
- **Nothing is cached.** `no-store` on every API answer, errors
  included.
- **Tenant isolation is tested as a whole.** Every route, every kind of
  user, after every kind of change; a route without a rule fails the
  suite.
- **Still not public.** All of these routes answer 404 in production and
  for any address that is not this machine, until rate limiting exists
  (Phase 4.5).
- **Tests never reach real systems.** No GitHub call, throwaway
  PostgreSQL and Redis, no `.env`, dummy values marked as such.

Known limits carried forward: refused admin attempts are only in the
application log; `TRUNCATE` and `DROP` are outside the audit trigger;
the audit log is never purged; a user whose access changed at GitHub
keeps the old view until the next sync (at most 15 minutes for a live
session, never beyond 45).

### Cost notes

- **Money spent in Phase 2: none.** No paid service was added. Sign-in,
  the user API and webhooks are free at this volume.
- **OpenAI: still no call possible.** No client, no key; `OPENAI_LIVE`
  stays false.
- **No new dependency in the whole phase.** `cryptography` was already
  installed; everything else is the standard library and what Phase 0
  and 1 brought.
- **GitHub requests are bounded.** A sync runs only for users with a
  live session, every 15 minutes, with a budget of requests and seconds
  per sync, and honours the waiting time GitHub asks for after a rate
  limit. A token is refreshed with exactly one request.
- **Storage is bounded, with one exception.** Ended sessions are deleted
  after 7 days, access rows that are too old every minute, the sign-in
  state after 10 minutes. `audit_log` only grows; at one row per admin
  request that is small.
- **CI time.** The suite grew from 936 tests after Phase 1 to 2,704. The
  isolation suite alone takes about two minutes, on free runners.

### What I should be able to explain in an interview

1. The OAuth authorization-code flow step by step, and what each of
   state, the browser cookie and PKCE protects against.
2. Why a GitHub App's user token and not an OAuth App, and what the
   user token can see.
3. What an open redirect is and how `next` is validated.
4. Authentication versus authorization, and where each happens in a
   request.
5. Why the session token is stored as a hash, and why SHA-256 is enough
   here but not for passwords.
6. Cookie flags: `HttpOnly`, `Secure`, `SameSite`, the `__Host-` prefix.
7. What CSRF is, why a cookie alone is not proof, and how the header
   token and the `Origin` check close it.
8. Fernet: what authenticated encryption gives, why each value names
   its user and purpose, and how keys are rotated without downtime.
9. Why sessions are rows on the server and not signed tokens (JWT), and
   what that buys at logout and revocation.
10. How the session limit stays correct when two sign-ins happen at the
    same time.
11. Why access is copied from GitHub at all, and why a copy must expire
    (fail closed).
12. How two jobs are kept from refreshing the same token, and why only
    one specific refresh error ends a user's access.
13. What happens, table by table, when a user revokes the App.
14. How a late or repeated event is kept from giving access back.
15. Time of check to time of use, `SELECT ... FOR SHARE`, and why the
    check is two statements and not one joined query.
16. What a capability object is and how `RepoGrant` makes "forgot the
    check" a type error.
17. Why every refusal is 404 and not 403, and how two 404s are shown to
    be indistinguishable.
18. How administrators are defined, why not a column, and why the audit
    row is written before the action in its own transaction.
19. What append-only means at database level and what a trigger does
    not cover.
20. Multi-tenancy in one database: where the tenant filter lives and how
    a test proves that every query carries it.
21. Model-based testing: world, model, route table, and why an
    unclassified route must fail.
22. Seeded random walks: what they find that fixed cases do not, and how
    a failure is repeated.
23. Why two lines of defence hide each other from tests, and three ways
    to test the second one.
24. Coverage versus mutation checks, with the numbers of this phase.
25. The one bug the isolation suite found in the source, why 503 versus
    404 mattered, and how a guard test keeps it fixed.

## 2026-12-27 - Phase 3.1: consent records, consent text, CONSENT_TEXT_VERSION

### Built

The ground for "reviews are OFF until an administrator of the repository
says yes": the text that is agreed to, the table that records who agreed
to what, and the one query that decides whether a consent counts. No
route gives or withdraws consent yet (Phase 3.2), and nothing calls
OpenAI (the SDK is not installed; a test checks that nothing imports it).

- **The consent text** (`core/consent_text.py`): version `v1`, in code.
  It says that changed lines plus up to 60 lines around each change go to
  OpenAI's API, that secret detection is not guaranteed and a missed
  secret is sent, that withdrawal stops new processing but code already
  sent cannot be recalled, and that consent ends, without coming back by
  itself, when the repository is removed or transferred or the App is
  suspended or uninstalled.
- **A text that was shown never changes.** A test compares every
  registered text, word for word, with a copy in `tests/golden/`. A
  change is a new version.
- **`CONSENT_TEXT_VERSION`** (default `v1`): which text is shown, and the
  only one whose acceptance counts. CodeSage refuses to start with a
  version it has no text for; the message names the setting, not the
  value.
- **`repo_consents`** (migration `0006`): one row per consent, with the
  repository, the installation it belonged to, who agreed (our user id
  and GitHub's numeric id), the text version and the time; and, when it
  ends, the time, the reason and (only for a withdrawal) the user.
- **A record, by rule of the database**: a trigger refuses `DELETE`,
  refuses any change to a revoked row, and on an open row allows only
  recording the revocation. Foreign keys are `RESTRICT`. A partial
  unique index allows one open consent per repository.
- **`active_consents(current_version)`**: THE definition of "has
  consent". Not revoked, for the text configured today, given under the
  installation the repository is in today, repository not removed, App
  neither suspended nor uninstalled.
- **Giving and withdrawing** (`record_consent`, `withdraw_consent`): take
  a `RepoGrant` and nothing else that says who or where. The grant must
  carry `admin`.
- **Ending, by the system**: at the end of every installation event a
  sweep revokes the consents the event made invalid. Six reasons:
  `user`, `superseded`, `repository_removed`, `repository_moved`,
  `installation_suspended`, `installation_ended`.
- **`GET /api/v1/consent-text`**: `{version, title, body}` for signed-in
  users, local-only like `/api/v1/me`, `Cache-Control: no-store`.
- **Migration `0007`**: adds the reason `installation_suspended` (see
  "Changed against the plan").

What the requirements map to:

| Requirement | Where |
|-------------|-------|
| Off by default for every repository | no row = no consent; no default, no event and no migration writes a row (tests for each) |
| A new text version needs fresh consent | `active_consents` compares the version; going back to an older version restores nothing, because accepting the newer one ended the older consent |
| Transfer, removal, uninstall end consent, no automatic restoration | the sweep revokes; the trigger refuses to un-revoke; re-added, transferred back and re-installed are each tested |
| A suspension ends consent too (decided during verification) | reason `installation_suspended`; lifting the suspension restores nothing; a "suspend" that arrives after its own "unsuspend" still ends what was agreed before |
| Secret detection is not guaranteed | in the text, and required by a test |
| Withdrawal cannot recall what was sent | in the text, and required by a test |
| No AI processing yet | no `openai` import anywhere, `OPENAI_LIVE=false`, consent switches nothing on (`reviews_enabled` is untouched) |

Changed against the plan:

- **System revocation moved from 3.3 into 3.1.** "No automatic
  restoration" cannot be promised by a query alone: a repository that is
  transferred away and back looks, to a query, exactly as on the day of
  the consent. So the consent has to be ended when it happens.
- **A lock, and `ConsentBusyError`.** Found while reading the lock order
  of the installation events (below, "the race").
- **A suspension revokes.** First built as a pause (not revoked, counts
  again when the suspension is lifted). Changed on the owner's decision:
  it ends the consent for good.
- **Migration `0007` instead of editing `0006`.** `0006` had already
  been handed over for manual verification. A migration that may have
  been applied somewhere is never edited: a database at `0006` would keep
  the old list of reasons and fail at the first suspension.
- **Pinned by a copy of the text, not by a SHA-256.** See "the mistake
  with the secret scan".
- **`v1` was reworded once** (to name the suspension). That was allowed
  only because nobody could accept it yet; from the commit of Phase 3 on,
  it is frozen.

#### The race

`record_consent` first ran without any lock of its own, relying on the
lock a `RepoGrant` holds on the user's access row. That is not enough
for a transfer: the event of the NEW installation does not touch the
access rows of the old one, so it does not wait.

```text
admin of A:  check access (repo in A) ......................... INSERT consent (A)
event of B:                    move repo to B, sweep: nothing to end, COMMIT
result:      an open consent under A for a repository in B.
             It does not count (installations differ) ... until the
             repository is transferred BACK to A. Then it would.
```

Now `record_consent` begins with
`SELECT ... FOR SHARE OF repositories, installations SKIP LOCKED` on the
repository's row and its installation's row:

- `FOR SHARE`: every event changes one of these two rows, so an event
  waits for a consent under way, and its sweep (a later statement, which
  sees what was committed meanwhile) ends that consent.
- `SKIP LOCKED`: if an event already holds a row, the consent does not
  wait; it is refused (`ConsentBusyError`). Waiting would be a deadlock,
  because the event in turn waits for the grant's lock on the access
  row.

#### The mistake with the secret scan

The first pin was a SHA-256 of the text in a test. `detect-secrets`
flags a 64-character hex string, and I marked the line with an inline
exception. A guard test from Phase 0.4 failed on the next full run: an
inline exception may only stand next to a labelled dummy value, and the
baseline must stay empty. A checksum is neither a secret nor a dummy, so
the rule had no place for it, and the rule is right to be that narrow.
The exception was removed and the pin became a copy of the text
(`tests/golden/consent_text_v1.txt`). That is the better pin anyway: a
failure shows which words changed. The lesson for me: after any change,
however small, the guard tests run again before a result is reported.

#### What the mutation check found

80 deliberate faults in the consent rules, run against the behaviour
tests only (the tests that read the source would catch every edit
trivially). 7 survived at first:

| Survivor | What was missing |
|----------|------------------|
| the re-read of the access row without its repository filter | a user with admin on two repositories in two installations; each record must name ITS installation |
| "an open consent under another installation is ended first" removed (2 mutations) | that state, built by hand, then a consent by the new owner |
| `withdraw_consent` without its repository filter | three consents, one withdrawal, two must stay. It would have ended every consent in the database |
| "installation uninstalled" removed from the sweep | the uninstall handler also marks every repository removed, which hid it; a test now builds the state where only the installation is marked |
| the version pattern in `is_known_version` | a text registered under a malformed name |
| two conditions in the late-suspension helper | not a missing test: the conditions were redundant (the sweep had already ended everything in those states). Removed. |

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/core/consent_text.py` | `ConsentText`, `CONSENT_TEXTS`, `LATEST_VERSION`, `is_known_version`, `text_for`. Imports nothing from the app. |
| `backend/src/app/core/config.py` | `consent_text_version` and its validator. |
| `backend/src/app/models/repo_consent.py` | The table, its five check constraints and the partial unique index; `REVOKE_REASONS`. |
| `backend/src/app/migrations/versions/0006_repo_consents.py` | Table, indexes, the function `repo_consents_keep_record` and the trigger `repo_consents_record_only`. |
| `backend/src/app/migrations/versions/0007_consent_ends_on_suspension.py` | Replaces the check constraint with the list of six reasons. |
| `backend/src/app/repositories/consents.py` | `active_consents`, `active_consent_for_grant`, `active_consent_for_repository`, `record_consent`, `withdraw_consent`, `end_invalid_consents`, `end_consents_given_until`; `ConsentBusyError`, `AdminGrantRequiredError`. |
| `backend/src/app/services/installations.py` | `_end_consents` at the end of both event handlers; `_end_consents_of_a_late_suspension`; `consents_ended` in the `installation_sync` log line. |
| `backend/src/app/services/consents.py` | `ConsentService`: knows the one current text. |
| `backend/src/app/api/routes/consent.py`, `api/deps.py`, `main.py` | The route, `get_consent_service`, the wiring. |
| `backend/tests/test_consents_repo.py` | 117 tests on PostgreSQL: default, giving, asking, versions, withdrawing, events, the trigger and constraints, races on real connections. |
| `backend/tests/test_consent_text.py` | 66 tests: the golden copy, what the text must say, versions, the setting, no `openai` import. |
| `backend/tests/test_consent_api.py` | 13 tests of the route. |
| `backend/tests/test_consent_setup.py` | 21 guard tests: both migrations, one definition, one writer, lock before read before write, the hook in both handlers. |
| `backend/tests/golden/consent_text_v1.txt` | The copy of `v1`. |
| `backend/tests/support/isolation.py`, `test_isolation_*.py` | A new kind of route, `SIGNED_IN` (needs a session, same answer for everybody), with its matrix test; `repo_consents` among the tenant tables. |
| `.env.example`, `README.md` | `CONSENT_TEXT_VERSION`; a section "Consent to AI reviews". |

### How it works

```text
  CONSENT_TEXT_VERSION=v1 --> Settings (start-up: is there such a text?)
                                 |
                                 v
  GET /api/v1/consent-text --> ConsentService.current_text() --> {version, title, body}

  (Phase 3.2: POST /repos/{id}/consent)
      require_repo_access(user, repo, ADMIN)    -> RepoGrant (locks the access row)
      record_consent(session, grant, version, now)
        1. lock repository + installation   FOR SHARE SKIP LOCKED   (else: busy)
        2. read the access row again        (admin? which installation? GitHub id?)
        3. end an open consent for another version / another installation
        4. INSERT ... ON CONFLICT (repository_id) WHERE revoked_at IS NULL DO NOTHING
        5. return active_consents(version) for this repository

  webhook: installation / installation_repositories
      lock installation FOR UPDATE -> apply the event -> delete access rows
      -> end_invalid_consents(installation)        uninstalled | moved | suspended | removed
      -> for "suspend" only: end_consents_given_until(received time of the last "unsuspend")

  (Phase 3.4: a pull request arrives)
      active_consent_for_repository(SYSTEM, repo, current_version)  -> None = skipped_no_consent
```

Two administrators at the same moment: both hold shared locks (which do
not block each other), both insert, and the partial unique index makes
the second insert wait for the first and then do nothing. Both get the
same record back.

The late "suspend": GitHub's deliveries can overtake each other. If the
"unsuspend" is processed first, the "suspend" that came before it is
stale and changes nothing on the installation, so a sweep that looks at
the stored state finds nothing. The handler therefore ends everything
that was agreed up to the moment the "unsuspend" was RECEIVED. Both
sides of that comparison are our own clock.

### Key concepts

- **Consent as a history, not a flag.** A column `consented` could say
  yes or no. It could not say who, to which words, when, or why it
  ended, and those are the questions asked afterwards.
- **One definition.** Everything that asks "has consent" is built on
  `active_consents`. A guard test fails if a second module writes its
  own query on the table.
- **Fail closed.** A consent counts only while every condition holds. A
  state nobody thought of is "no consent".
- **Revoke, do not rely on the query.** A condition in a query describes
  the present. "Never again" is about the past, and only a stored fact
  (the revocation) can carry that.
- **A trigger for what must never happen.** Application code can have a
  bug; a `BEFORE UPDATE OR DELETE` trigger holds whoever sends the
  statement.
- **A partial unique index as a lock.** "At most one open consent per
  repository" is a rule AND the thing that serialises two inserts.
- **`FOR SHARE` versus `FOR UPDATE`, and `SKIP LOCKED`.** Shared locks
  let readers of the same kind pass and keep writers out. `SKIP LOCKED`
  turns "wait" into "no row", which is how a possible deadlock becomes a
  polite refusal.
- **Never edit an applied migration.** A new one, even for one line.
- **A golden copy.** The expected output lives in a file next to the
  tests; a change to it is a visible, reviewable diff.

### Decisions

- **A history table with one open row per repository.** Rejected:
  columns on `repositories` (`consented_at`, `consented_by`). Shorter,
  and no history: a second consent would overwrite the first.
- **Texts in code, not in a table.** Rejected: a `consent_texts` table.
  Then a text could be edited at runtime, and the record of what was
  agreed to would depend on a row somebody can change.
- **The functions take a grant, never ids.** There is no argument with
  which a caller could name another user or another repository.
- **Who consents, and under which installation, comes from the access
  row**, read again inside the write. Not from the request and not from
  the repository's row alone.
- **No waiting on an installation event.** Refuse and let the client try
  again. Rejected: lock the repository row and wait (deadlocks with the
  event, which waits for the grant's lock).
- **`revoked_at = greatest(now, granted_at)`.** Two servers, two clocks;
  a revocation must never be dated before the consent.
- **A reason for every ending**, and a user only for a withdrawal. A
  check constraint ties the two together.
- **A suspension ends consent** (owner's decision). The stricter reading
  of "explicit consent": the App was switched off by the account, and
  switching it on again is not the same act as agreeing to send code.
- **Consent switches nothing on.** `reviews_enabled` is a second switch
  (Phase 3.3). A consent row is a fact about what was agreed.

Known limits:

- Consent given by somebody who later loses `admin` stays until an
  administrator withdraws it.
- `TRUNCATE` and dropping the table are not covered by the trigger; the
  application's database user owns the table.
- The downgrade of `0007` fails, on purpose, while a row holds the new
  reason.
- The late-suspension rule can end one consent too many if an
  "unsuspend" is recorded for an installation that was never suspended
  and a stale "suspend" follows. It errs towards asking again.

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe up
uv run poe db-upgrade                # ... -> 0006 -> 0007
uv run poe db-current                # 0007 (head)

docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "SELECT count(*) FROM repo_consents;"
docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "\d repo_consents"
docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_repo_consents_revoke_reason_known';"

uv run poe dev                       # terminal 1
# terminal 2, inside frontend/:  npm.cmd run dev
# Signed in:     http://127.0.0.1:5174/api/v1/consent-text  -> version v1, title, body
# Not signed in: the same address                           -> 401

# A version without a text: CodeSage does not start.
$env:CONSENT_TEXT_VERSION = "v2"; uv run poe dev
Remove-Item Env:CONSENT_TEXT_VERSION

uv run poe test-up
uv run pytest tests/test_consents_repo.py tests/test_consent_text.py tests/test_consent_api.py tests/test_consent_setup.py --no-cov -q    # 217 passed
uv run poe lint
uv run poe test-cov                  # 2925 passed, 2 skipped, 98.83%
uv run poe test-down
```

Measured: 2,925 passed, 2 skipped; coverage 98.83% (5,107 statements, 43
missed, 898 branches); unit-only run 1,873 passed, 2 skipped, 1,052
deselected; isolation suite 156; mutation check 80 of 80 caught after
the fixes above; a smoke test against the real API and worker processes
on the test containers, 38 of 38.

### Interview Q&A

**Q: How do you make sure code is never sent to the AI provider without
consent, and that consent cannot come back by itself?**
A: Consent is a row, not a flag: who, for which repository, under which
installation, to which version of the text, when. One query decides
whether a row counts, and everything that asks is built on it; no row
means no. For "cannot come back" a query is not enough, because a
repository that is transferred away and back looks the same as before.
So every event that invalidates a consent revokes it in the same
transaction, with a reason, and a database trigger refuses to change a
revoked row or delete any row. Coming back always means a new row, which
only an administrator can create.

**Q: Two things happen at the same moment: an administrator consents and
the repository is transferred. What happens?**
A: The consent takes a shared lock on the repository's row and its
installation's row before it reads anything. The transfer has to change
the repository's row, so it waits; when it continues, the consent is
committed and the transfer's clean-up statement sees it and ends it. If
the transfer got there first, the consent finds the row locked. It does
not wait, because the transfer may be waiting for a lock the consenting
request holds, which would be a deadlock; `SKIP LOCKED` returns no row
and the request is refused with "try again". I tested both orders on
real connections, with the event started while the consent was open.

**Q: Why is the consent text in the source code and not in the
database?**
A: Because the text is part of the evidence. If it lived in a table,
somebody could edit it after people agreed, and the record would point
at words nobody accepted. In code it goes through review, it cannot be
changed at runtime, and a test compares every version with a stored copy
so that an edit fails the build. Changing what is asked means adding a
new version and pointing a setting at it; from that moment consents for
the old version stop counting and everybody is asked again.

### Gotchas

- A lock in one module can be undone by a foreign-key check in another:
  an `INSERT` takes `FOR KEY SHARE` on every row it references. An event
  that holds the installation `FOR UPDATE` blocks that, silently, at the
  insert. Taking the shared lock first makes the wait (or the refusal)
  happen where it is expected.
- `FOR KEY SHARE` would not have been enough on the repository row: an
  `UPDATE` of non-key columns does not conflict with it. `FOR SHARE`
  does.
- With `READ COMMITTED`, every statement sees what was committed before
  IT started, not before the transaction started. That is why a sweep
  that runs after a wait sees the consent it waited for.
- A grant records the permission the user HOLDS, not the one the route
  asked for. A check for `read` on a repository the user administers
  yields a grant with `admin`.
- pytest fixtures roll back, identity columns do not: ids keep counting
  across tests. Compare ids with each other, not with numbers.
- In the tests, GitHub's clock (`at(minute)`) and ours (the moving test
  clock) are different timelines. A test about "received before or
  after" has to pass our clock as the delivery's receive time.
- `--cov=app` on the command line overrides `source` in
  `pyproject.toml`, and the migration files then show as never
  executed. Plain `--cov` uses the project's settings.
- A check that is always true next to another one cannot be killed by a
  mutation. Sometimes the answer is a test for a state the code never
  produces; sometimes the line was simply not needed.

## 2026-12-27 - Phase 3.2: giving and withdrawing consent, verified live with GitHub

### Built

The three requests a repository's administrator uses, and the rule that
stands behind them: what CodeSage has stored is not enough to change a
consent. GitHub is asked at that moment, with the user's own token.
Consent still switches nothing on (`reviews_enabled` is Phase 3.3), and
nothing calls OpenAI.

- **`GET /api/v1/repos/{repo_id}/consent`** (anybody who may see the
  repository): `repository_id`, `active`, `current_text_version`,
  `granted_at`, `granted_by_you`, `can_change`. Nobody is named. GitHub
  is not asked.
- **`POST /api/v1/repos/{repo_id}/consent`** with
  `{"consent_text_version": "v1", "accepted": true}`: records the
  consent. Giving it twice, or by a second administrator, keeps the
  first row.
- **`DELETE /api/v1/repos/{repo_id}/consent`**: withdraws it (reason
  `user`). Withdrawing what is not there answers 200 and asks nobody.
- **Two things must both say "admin"**: the stored permission (fresh,
  at most 45 minutes old) and GitHub's live answer. Without the stored
  one the answer is 404 and no request to GitHub is spent.
- **The live check** (`services/admin_check.py`): lists the
  repositories of the installation that the user can reach
  (`GET /user/installations/{id}/repositories`) until the repository
  shows up, and reads its permission flags. Its answer is one of four
  verdicts:

  | Verdict | When | Giving | Withdrawing |
  |---|---|---|---|
  | `admin` | GitHub lists the repository with `admin` | recorded | recorded |
  | `denied` | lower role, not listed, installation refused, token rejected, no token | 404 | 404 |
  | `unavailable` | GitHub unreachable, 5xx, rate limited | 503 | **allowed on the stored permission, audited** |
  | `unverifiable` | listing longer than the request limit, stored token unreadable, refresh refused for our own mistake | 503 | 503 |

- **The one exception**, withdrawal while GitHub cannot answer: a fresh
  stored `admin` is enough, and in the same transaction a row goes to
  `audit_log` (`consent.withdraw_unverified.github_unavailable` or
  `.github_rate_limited`, target `repository`). Only when a consent was
  really ended. A "no" from GitHub is never followed by a fallback, not
  even if GitHub goes down a second later: after a no, the check deletes
  the user's stored access row for that repository and requests a sync.
- **GitHub's answer is evidence with an age.** The check returns a
  sealed `LiveAdminProof` (user, GitHub's repository id, GitHub's
  installation id, the moment of the QUESTION). `record_consent` and
  `withdraw_consent` cannot be called without one, and refuse it if it
  belongs to another user, is older than 60 seconds or from the future,
  or names another repository or installation than the database shows
  now.
- **A request under way cannot bring back what was withdrawn.** Giving
  is refused if any consent of the repository ended at or after the
  moment GitHub was asked (reason other than `superseded`). So a
  consent request that was verified before a withdrawal, a removal or a
  suspension, and arrives after it, answers 409.
- **Requests for one repository take turns**: give, withdraw and the
  unverified withdrawal take a transaction-level advisory lock on the
  repository first.
- **`CONSENT_CHECK_MAX_REQUESTS`** (default 10, 1 to 50): the most
  requests one check may send. An installation with more repositories
  than that times 100 gets "could not be verified" (503), never a guess.
- **No transaction is open while GitHub is asked.** Transaction 1 reads,
  the question goes out, transaction 2 checks the stored permission
  again and writes.

A source bug the tests found: `"accepted": 1` was taken as a yes
(pydantic compares a `Literal[True]` with `==`, and `1 == True`). Now
only the JSON value `true` is.

What differs from the approved plan, and why:

| Plan | Built | Why |
|---|---|---|
| Version compared first | After the stored-admin check, before GitHub | Somebody who is no administrator learns nothing, not even which version is current. |
| Token rejected: 503 | 404 (`denied`, `token_rejected`) | A 401 for the token that is still stored is GitHub's answer about this user, not an outage; a 503 would have opened the fallback. A token replaced meanwhile is asked once more, never a third time. |
| After a no: queue a sync | Also delete the stored row | Otherwise the next request, during an outage, would find "stored admin" and fall back. |
| Proof: who, where, how old | Also "nothing ended since the question", and an advisory lock | Found while testing the order "verified, then withdrawn, then written". |
| Fallback when GitHub "cannot answer" | Only for an outage or a rate limit | "Listing too large" or "our key is missing" is not GitHub being down; the fallback would otherwise be reachable by configuration. |

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/services/admin_check.py` | New. `Verdict`, `AdminCheck` (a proof exists exactly when the verdict is `admin`), `LiveAdminVerifier` (`verify`, `_ask`, `_judge`, `_forget_stored_access`), `build_live_admin_verifier`. |
| `backend/src/app/repositories/context.py` | `LiveAdminProof`, `issue_live_admin_proof`, `require_live_admin_proof`. |
| `backend/src/app/repositories/consents.py` | `PROOF_MAX_AGE`, `StaleProofError`, `ConsentTarget`, `consent_target`, the proof checks, the advisory lock, `withdraw_consent_unverified`, `UNVERIFIED_WITHDRAWALS`. |
| `backend/src/app/services/consents.py` | `RepositoryConsentService` (`state_for`, `give`, `withdraw`), `ConsentState`, `RequestRecord`. |
| `backend/src/app/api/routes/consent.py` | The three routes; the body model that takes only `true`. |
| `backend/src/app/github/user_api.py` | `find_installation_repository`: stops at the page that holds the repository. |
| `backend/src/app/repositories/audit_log.py` | `add_repository_entry`: actor and target come from an admin grant, nothing from the caller. |
| `backend/src/app/repositories/repo_access.py` | `delete_repository_access` (one user, one repository). |
| `backend/src/app/core/errors.py`, `api/error_handlers.py` | `ConsentTextMismatchError`; `ServiceUnavailableError` may carry `Retry-After` (1 to 3600 s); an error's own header cannot replace `no-store`. |
| `backend/src/app/core/config.py`, `api/deps.py`, `main.py` | The setting; `get_repository_consent_service`, `get_request_record`; the wiring. |
| `backend/tests/test_consent_proofs.py` | 60 tests of the data layer: the proof's rules, "ended since asked", the audited withdrawal, atomicity, races on real connections. |
| `backend/tests/test_admin_check.py` | 47 tests: every verdict and reason, the proof's age, the correction after a no, the token rules, the request limit, the log line, the settings. |
| `backend/tests/test_consent_service.py` | 89 tests: both checks, the version, the fallback and where it stops, events during the GitHub call, concurrency. |
| `backend/tests/test_repo_consent_api.py` | 71 tests over HTTP: answers, CSRF, body strictness, 404/409/422/503, `Retry-After`, `no-store`. |
| `backend/tests/support/isolation.py`, `test_isolation_*.py` | The three routes in the matrix; a model of who has consent; a stand-in GitHub that answers from the model; the consent state of every repository is checked for every actor after every step. |
| `backend/tests/support/consent.py`, `support/authz.py`, `support/access.py` | Stand-ins and helpers for the above. |
| `.env.example`, `README.md` | `CONSENT_CHECK_MAX_REQUESTS`; "Giving and withdrawing", "GitHub's answer is evidence with an age", the limits. |

### How it works

```text
POST /api/v1/repos/7/consent   {"consent_text_version": "v1", "accepted": true}
  |
  |  session cookie -> user          no session: 401
  |  X-CSRF-Token   -> matches       no / wrong: 403 csrf_failed
  |  body           -> strict model  anything else: 422
  v
RepositoryConsentService.give
  |
  |  TRANSACTION 1 (short)
  |    require_repo_access(user, 7, ADMIN)      no fresh stored admin: 404
  |    consent_target(grant) -> GitHub's repository id, installation id
  |  commit
  |
  |  accepted version == CONSENT_TEXT_VERSION ? no: 409 consent_text_mismatch
  |
  |  NO TRANSACTION OPEN
  |    LiveAdminVerifier.verify
  |      token of the user (refreshed if needed)
  |      asked_at = now
  |      GET /user/installations/{id}/repositories, page by page
  |      -> AdminCheck(verdict, reason, proof?)
  |         denied: delete the stored row, request a sync
  |
  |  verdict not admin: 404 (denied) or 503 (+ Retry-After)
  |
  |  TRANSACTION 2
  |    require_repo_access(user, 7, ADMIN)      again: it may have ended
  |    record_consent(grant, version, proof, now)
  |      proof: same user? 0..60 s old?         no: StaleProofError -> 409
  |      advisory lock on repository 7
  |      lock repository + installation FOR SHARE SKIP LOCKED
  |                                             busy: 409
  |      same GitHub ids as the proof?          no: 409
  |      a consent ended since asked_at?        yes: 409
  |      open consent for this version?         yes: return it
  |      else: supersede the old one, INSERT
  |  commit
  v
200 {"repository_id": 7, "active": true, "granted_by_you": true, ...}
```

`DELETE` is the same with two differences. If there is no open consent,
it returns after transaction 1. And if the verdict is `unavailable`,
transaction 2 calls `withdraw_consent_unverified`, which needs no proof,
ends the consent and writes the audit row with the request's method,
route template and request id; either both happen or neither.

### Key concepts

- **Capability object.** `LiveAdminProof` cannot be constructed outside
  the module that defines it (a module-private seal, as with
  `RepoGrant`). A function that requires one in its signature cannot be
  called by code that skipped the check; the type checker and a runtime
  check both enforce it. "Did somebody verify?" stops being a
  convention.
- **TOCTOU (time of check, time of use).** Between GitHub's answer and
  our write, the world can change. The proof carries the time of the
  question (the older end of the interval), and the write re-checks
  everything it can see locally: the user, the place, the age, and that
  nothing ended in between.
- **No lock across a network call.** A transaction that stays open while
  we wait for GitHub would hold row locks for seconds and a pooled
  connection for as long. Two short transactions with the call between
  them cost a second authorization check and the proof.
- **Advisory lock.** `pg_advisory_xact_lock(key)` locks a number, not a
  row; it is released at commit or rollback. The key is a hash of
  `codesage.repo_consent:<id>`. It orders requests that would otherwise
  not conflict on any row (a withdrawal with nothing to update yet).
- **Fail closed, with one deliberate exception.** If we cannot verify,
  we refuse. The exception goes in the direction that protects the
  user (stopping the sending of code), needs the stronger of the two
  local facts, and leaves a record.
- **Three kinds of "not yes".** A no (GitHub answered), an outage
  (GitHub could not answer), and our own inability (limit, key). They
  look alike in an `except` clause and must not be treated alike; that
  is why the verdict is an enum and not a boolean.
- **Idempotence.** The same request twice gives the same state and one
  row: a retry after a lost response is safe.
- **`Retry-After`.** With a 503 we pass on the waiting time GitHub gave
  for a rate limit, bounded to 1..3600 seconds.

### Decisions

1. **Ask GitHub through the installation's repository listing.** It is
   the documented endpoint for a GitHub App user token, the access sync
   already uses it, and it works on ids. One request per 100
   repositories. *Rejected:* `GET /repos/{owner}/{repo}`, one request,
   but it needs the name, and a stored name is stale after a rename.
2. **Stored and live must both hold.** Somebody promoted a minute ago
   waits for the next sync. *Rejected:* trusting only GitHub's live
   answer, which would let every signed-in user spend GitHub requests on
   any repository id and learn from the answers which ids exist.
3. **Withdrawal survives a GitHub outage.** *Rejected:* always live, as
   PLAN.md's wording says: an administrator whose token is rate limited
   could not stop the reviews for up to an hour.
4. **The proof is a required argument of the data layer**, valid 60
   seconds. *Rejected:* a boolean `verified=True`, which any caller can
   pass.
5. **`GET .../consent` exists**, although PLAN.md does not list it: the
   dashboard needs the state.
6. **A request limit instead of an unbounded listing.** Beyond it the
   answer is 503 for giving and for withdrawing.
7. **The routes stay local-only** until rate limiting exists
   (Phase 4.5): each `POST` can cost up to ten GitHub requests.
8. **GitHub's no corrects what is stored.** The row is deleted at once.
   The user loses sight of that repository until the next sync writes
   what GitHub says then.
9. **404, not 403, for every refusal about the repository.** The same
   answer as for a repository that does not exist.

### Commands (PowerShell)

```powershell
# Inside backend/. No migration in this step.
uv run poe dev                       # terminal 1
# terminal 2, inside frontend/:  npm.cmd run dev
# Sign in at http://127.0.0.1:5174, then in the browser's console:
```

```js
const csrf = (await (await fetch('/api/v1/me')).json()).csrf_token;
console.table((await (await fetch('/api/v1/repos')).json()).repositories);
const id = 1;  // an id whose permission is "admin"
const url = `/api/v1/repos/${id}/consent`;
const call = async (method, body, withCsrf = true) => {
  const headers = {'Content-Type': 'application/json', ...(withCsrf ? {'X-CSRF-Token': csrf} : {})};
  const r = await fetch(url, {method, headers, body: body && JSON.stringify(body)});
  console.log(r.status, r.headers.get('cache-control'), await r.json());
};
const yes = {consent_text_version: 'v1', accepted: true};
await call('GET');                                                // 200, active false
await call('POST', yes, false);                                   // 403 csrf_failed
await call('POST', {consent_text_version: 'v2', accepted: true}); // 409 consent_text_mismatch
await call('POST', {consent_text_version: 'v1', accepted: 1});    // 422
await call('POST', yes);                                          // 200, active true
await call('DELETE');                                             // 200, active false
```

```powershell
# The outage: the API cannot reach GitHub (a proxy address nobody listens on).
$env:HTTPS_PROXY = "http://127.0.0.1:9"; uv run poe dev
#   POST   -> 503, also when the consent already exists: giving always asks GitHub
#   DELETE -> 200, log line consent_withdrawn ... verified_with_github=False
Remove-Item Env:HTTPS_PROXY

docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "SELECT id, repository_id, granted_at, revoked_at, revoke_reason FROM repo_consents ORDER BY id;"
docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "SELECT action, method, route, target_type, target_id FROM audit_log WHERE action LIKE 'consent.%';"

uv run poe test-up
uv run pytest tests/test_consent_proofs.py tests/test_admin_check.py tests/test_consent_service.py tests/test_repo_consent_api.py --no-cov -q    # 267 passed
uv run poe lint
uv run poe test-cov                  # 3323 passed, 2 skipped, 98.91%
uv run poe test-down
```

Measured: 3,323 passed, 2 skipped; coverage 98.91% (5,469 statements,
43 missed, 972 branches); unit-only run 1,997 passed, 2 skipped, 1,326
deselected; isolation suite 173 (the 10-seed random walk unchanged);
mutation check 121 deliberate breakages, 115 caught, 6 with no
observable effect; a smoke test against the real API and worker
processes on the test containers, 36 of 36. Manually verified against
GitHub with the running app: give, withdraw, CSRF, and the withdrawal
during a simulated outage with its audit row.

### Interview Q&A

**Q: Your database already stores each user's permission. Why ask GitHub
again before recording consent?**
A: Because the stored value is a copy, up to 45 minutes old, and consent
decides whether a company's code is sent to a third party. Somebody who
lost admin ten minutes ago must not be able to give it. So two things
must agree: the stored permission, which costs nothing and filters out
everybody who has no business asking, and GitHub's answer at that
moment, fetched with the user's own token so it is GitHub's view of this
person. The result is not a boolean but a sealed object that the data
layer requires as an argument, so no code path can write a consent
without having asked.

**Q: GitHub's answer arrives after a network call. What if things change
while you wait?**
A: That is a time-of-check to time-of-use gap, and I treat the answer as
evidence with an age. I do not hold a transaction open during the call.
The proof records when the question was asked, and the write, in a new
transaction, re-checks the stored permission, takes a per-repository
advisory lock, and refuses the proof if it is older than 60 seconds,
names another repository or installation than the database shows now,
or if any consent of that repository ended after the question was asked.
The last rule covers the case I found by testing: a consent request
verified before a withdrawal but written after it would otherwise have
restored the consent. The request gets a 409 and asks again.

**Q: What happens when GitHub is down?**
A: It depends on the direction. Giving consent fails closed: 503,
nothing written, with GitHub's `Retry-After` passed on when there is
one. Withdrawing is allowed on the fresh stored permission, because
refusing would mean code keeps being sent while the owner is trying to
stop it. That path writes an audit row in the same transaction, with a
fixed action name that says it was not verified and why. The fallback
has a narrow entrance: only an outage or rate limit, never a "no" from
GitHub, and never our own problems such as a listing that exceeds the
request limit. And after a "no" the stored permission is deleted, so a
no followed by an outage is still a no.

### Gotchas

- `Literal[True]` in pydantic accepts `1` and `1.0`: literals are
  compared with `==`. `strict=True` does not change that. A
  `BeforeValidator` with `value is not True` does.
- Body validation runs before the route's code: a malformed body
  answers 422 before the permission check. It is the same 422 for every
  repository id, so it tells nothing; but "404 comes first" would be the
  wrong thing to say.
- A proof without the verdict `admin` (or the reverse) is now impossible
  to construct. Before, two conditions in the service guarded a state
  that the checker "never produces"; the mutation check showed that no
  test could tell them apart.
- The check deletes the stored row after a no, so the service's own
  refusal looked untested from outside: the second look at the stored
  permission failed anyway. A stand-in that says no WITHOUT deleting
  shows that the no alone decides.
- Two 401s end the check whichever tokens they were for. "It is a
  different token now" can be true every time (somebody signing in in a
  loop) and is still no reason to ask a third time.
- httpx (and githubkit on top of it) honours `HTTPS_PROXY` from the
  environment. Useful to simulate "GitHub unreachable" for one process;
  also a reminder that an environment variable can redirect requests
  that carry tokens.
- A sync that runs at the same clock instant as the previous one is
  discarded as stale. Tests advance the clock by a second first.
- A mutation run that is killed half-way leaves a file in its broken
  form. Keep a copy of the source and compare hashes before trusting
  the tree again.
- Guard tests that said "no route changes anything" had to be restated
  when routes appeared that do. The useful form is per route and per
  actor: who may change what, and that everything else is unchanged.

## 2026-12-28 - Phase 3.3: the reviews switch, one consent gate, and test connection safeguards

### Built

**Part 1: reviews run only with a consent AND a switch.** Consent says
"you may". The switch says "please do". Both are needed, and nothing
switches reviews on except an administrator's own request.

- **`PUT /api/v1/repos/{repo_id}/reviews`** with `{"enabled": true}` or
  `{"enabled": false}`. The answer is the consent state, which now also
  carries `reviews_enabled`.

  | Request | Needs | GitHub asked? |
  |---|---|---|
  | on | a consent that counts, stored `admin`, GitHub's `admin` at that moment | yes; 503 if it cannot answer, no fallback |
  | off | stored `admin` | never, so it works during an outage |

- **One central gate**: `reviews_allowed(current_version)` in
  `repositories/reviews.py` is a single SQL condition: switch on AND a
  consent that counts for the current text. The consent state, both
  repository lists and the admin list show its answer.
  `review_gate_for_repository` asks the same question for the worker.
- **Every ending of a consent switches the reviews off**: withdrawal,
  removal, transfer, suspension, uninstallation, and also the acceptance
  of a new text (the strict alternative). A new consent never switches
  them back on.
- **The database enforces it too** (migration `0008`, two triggers): the
  switch cannot be on without an open consent of the repository's present
  installation, and revoking a consent row clears the switch in the same
  transaction, whoever does it.
- **A late request cannot undo a decision.** Switching on is refused with
  409 if, since GitHub was asked, a consent of the repository ended or an
  administrator switched the reviews off. Each switching off records its
  moment in the new column `reviews_disabled_at`, also when the switch
  was off already. On an exact tie, off wins.

**Part 2: a test can no longer reach the development services.**
Before, `make_settings()` in the tests set two dummy passwords and
nothing else, so an app built from it pointed at the application's
defaults: the development PostgreSQL and Redis. One new test let such an
app open its own connection. It made ONE login attempt against the
development database, which was rejected for a wrong password; nothing
was read or written. That test was fixed at once, and then the cause:

- **Safe defaults.** `make_settings()` now points at the test PostgreSQL
  (55433) and the test Redis (56380). Another target has to be named.
- **A connection guard**, `tests/support/connection_guard.py`, installed
  when `conftest.py` is imported, before any test module. It is an
  allowlist: host, port, user and database must be exactly the test
  values. Anything else is refused before a socket is opened.
- **It fails closed.** If a library upgrade moves a function the guard
  relies on, no test runs. A refusal fails the test even if the
  application swallowed the error. A test that takes the guard off fails,
  and the guard is put back.
- A test that provokes a refusal on purpose says so with
  `expecting_refusals()`; `as_outage=True` raises the error of a dead
  service instead.

What differs from the approved plan, and why:

| Plan | Built | Why |
|---|---|---|
| New files `services/review_switch.py`, `api/routes/reviews.py` | Methods of `RepositoryConsentService`, route in `routes/consent.py` | Same checks, same locks, same state object. |
| Triggers only | Also the column `reviews_disabled_at` | Without the moment, an enable request older than a switching off cannot be recognised. |
| Not mentioned | A user's request answers 409 "try again" while an installation event holds the repository | Nobody waits behind an event, so the two cannot deadlock. |
| Not mentioned | Switching on what is already on asks nobody | Saves GitHub requests; nothing would change. |

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/repositories/reviews.py` | New. The gate, `ReviewGate`, `enable_reviews`, `disable_reviews`. |
| `backend/src/app/migrations/versions/0008_reviews_need_consent.py` | New. The column, both triggers, and a data fix that clears switches without a consent. |
| `backend/src/app/repositories/consents.py` | `repositories_with_consent`, `consent_ended_since`; the lock order: repository row before consent row. |
| `backend/src/app/services/consents.py`, `api/routes/consent.py` | `enable_reviews`, `disable_reviews`; the `PUT` route with a strict body. |
| `backend/src/app/repositories/tenant.py`, `admin.py`, `services/repositories.py`, `services/admin.py`, `main.py` | The lists show the gate's answer; the current text version is passed in. Without one, everything is "off". |
| `backend/src/app/core/errors.py`, `models/repository.py` | `ConsentRequiredError` (409 `consent_required`); the column. |
| `backend/tests/test_reviews_switch.py`, `test_reviews_api.py`, `test_reviews_setup.py` | 72, 45 and 19 tests: rules and races, HTTP, structure. |
| `backend/tests/test_isolation_matrix.py`, `test_isolation_lifecycle.py` | 12 new isolation tests for the switch. The 10-seed random walk is unchanged. |
| `backend/tests/support/connection_guard.py`, `test_connection_guard.py` | New. The guard and its 78 tests. |
| `backend/tests/conftest.py` | Safe defaults, `install()`, the fixture `_fail_on_refused_connections`. |
| `README.md` | "The reviews switch"; how tests are kept off other services. |

### How it works

```text
PUT /api/v1/repos/7/reviews {"enabled": true}
  session, CSRF, strict body               401 / 403 / 422
  TRANSACTION 1   stored admin?            no: 404
                  consent that counts?     no: 409 consent_required
                  already on?              yes: 200, GitHub not asked
  NO TRANSACTION  GitHub: admin now?       no: 404, no answer: 503
  TRANSACTION 2   stored admin again
                  advisory lock, installation row, repository row
                                           busy: 409
                  anything ended or switched off since the question?
                                           yes: 409
                  consent still there?     no: 409 consent_required
                  reviews_enabled = true   (trigger checks once more)
```

```text
any connection in the test process
  asyncpg.connect / pool / SQLAlchemy / DSN / PG* variables
     -> asyncpg.connect_utils._connect_addr      <- guard, address resolved
  redis client / job queue / TLS / unix socket
     -> AbstractConnection.connect, *._connect   <- guard
  exactly the test service?  yes: go on
                             no: remember it, raise; the test fails
```

### Key concepts

- **Derived answer, stored wish.** The stored column means "somebody
  wanted reviews". Whether reviews may run is computed when asked, so a
  new consent text stops all reviews without writing a single row.
- **Defence in depth.** The service refuses, the data layer refuses, the
  trigger refuses. Each covers a mistake in the one before it.
- **Tombstone timestamp.** `reviews_disabled_at` remembers that something
  was switched off, so an older request can be told from a newer one. A
  boolean cannot do that.
- **Lock ordering.** Deadlock needs two transactions that take the same
  locks in opposite order. Events lock repository rows and then consent
  rows; everybody else does the same, and user requests never wait
  (`SKIP LOCKED`, then 409).
- **Chokepoint.** Guard the one low function every path goes through, not
  the many paths. There the address is already resolved, so connection
  strings and environment variables need no parsing of their own.
- **Allowlist over denylist.** "Not port 55432" would let a production
  address through. "Only the test service" does not.
- **A swallowed error is still an error.** A readiness check turns every
  exception into "not ready". That is why refusals are recorded as well
  as raised.

### Decisions

1. **Switch and consent are two things.** *Rejected:* deriving the switch
   from the consent; giving consent would then start reviews.
2. **On needs GitHub's live answer, off never does.** Stopping must
   always be possible.
3. **Strict re-enabling after every ending**, a new text included.
   *Rejected:* keeping the switch across a new text.
4. **Triggers as the last line.** *Rejected:* a CHECK constraint, which
   cannot look at another table.
5. **The guard patches the drivers.** *Rejected:* checking `Settings`; a
   connection built by hand would never pass that check.
6. **Outage tests get a simulated outage.** Seven tests used to connect to
   port 1, where nothing listens. The guard refuses that port like any
   other and raises a dead service's error. *Rejected:* an exception in
   the allowlist.

### Multi-agent build and review of the safeguards

Six agents on Opus 5.6, at most two at the same time: two builders with
separate files, one integrator, two reviewers who changed nothing, one
fixer. A first run on another model was stopped; its finished edits were
checked and kept. Only one agent at a time ran database tests.

| Finding | By | Result |
|---|---|---|
| The guard's "am I installed?" looked at its own bookkeeping, not at the library functions. A test that restored an original function would have switched it off for all later tests, unnoticed. | bypass reviewer | Fixed: every function is checked before and after each test; new tests. |
| A comment said fixtures run in file order. pytest uses the alphabetical order of their names. | second reviewer | Fixed: the other fixtures ask for the guard's fixture explicitly. |
| The texts did not say that subprocesses are not covered. | second reviewer | README and docstring say it now. |
| A way from a test to a development service | both | None found. |

### Commands (PowerShell)

```powershell
# Inside backend/.
uv run poe db-upgrade; uv run poe db-current     # 0008 (head)
uv run poe dev                                   # terminal 1
# terminal 2, inside frontend/:  npm.cmd run dev
```

```js
const csrf = (await (await fetch('/api/v1/me')).json()).csrf_token;
const id = 1;  // an id whose permission is "admin"
const call = async (method, what, body) => {
  const r = await fetch(`/api/v1/repos/${id}/${what}`, {method,
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: body && JSON.stringify(body)});
  console.log(r.status, await r.json());
};
await call('PUT', 'reviews', {enabled: true});   // 409 consent_required
await call('POST', 'consent', {consent_text_version: 'v1', accepted: true});
await call('PUT', 'reviews', {enabled: true});   // 200, reviews_enabled true
await call('DELETE', 'consent');                 // 200, reviews_enabled false
```

```powershell
# The database's own rule, on a repository without a consent:
docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "UPDATE repositories SET reviews_enabled = true WHERE id = 1;"
#   ERROR:  repositories: reviews need an open consent

uv run poe test-up
uv run pytest tests/test_connection_guard.py --no-cov -q    # 78 passed
uv run poe lint
uv run poe test-cov                  # 3557 passed, 2 skipped, 98.94%
uv run poe test-down
```

Measured: 3,557 passed, 2 skipped (3,472 before the safeguards); coverage
98.94% (5,628 statements, 43 missed, 1,000 branches). Mutation check of
the switch: 99 deliberate breakages, 95 caught, 4 with no observable
effect. Of the guard: 16 of 16 caught. Smoke test of the switch against
the real API and worker processes on the test containers: 64 of 64.
Manually verified, both parts.

### Limitations

- The guard covers the test process, not a program a test might start,
  and only asyncpg and redis-py, the two drivers in use.
- It is checked at the start and end of each test. A test that removes it
  and connects in between is reported afterwards, not stopped.
- The seven outage tests no longer see a real refused connection of the
  operating system.
- `test_ready_wires_the_real_dependencies_to_the_test_database` failed
  once during the build and its output was not kept. It passed in 32
  repeats and in the final run. A short stall against its 2-second
  timeout is possible, not confirmed.
- `PUT .../reviews` is local-only until rate limiting (Phase 4.5).
- Nothing is reviewed yet: the switch has no pipeline behind it.

### Interview Q&A

**Q: An administrator withdraws consent while a colleague's "enable"
request waits for GitHub. What happens?**
A: The withdrawal wins. The enable request carries the time GitHub was
asked. When it comes back, it takes the repository's lock and compares:
did a consent end, or were the reviews switched off, at or after that
time? If so it gets a 409, even if a new consent exists by then. And if
my code forgot that check, a database trigger would still refuse a
switch without an open consent.

**Q: Why compute "reviews allowed" instead of storing it?**
A: Because it depends on things that change without touching the
repository row, above all which consent text is current. A stored answer
would need an update for every repository at that moment, and a crash
half-way would leave some of them wrong. One SQL condition, used
everywhere, has no such window and only one place to review.

**Q: How do you make sure tests never touch a real database?**
A: In three layers. No test can read `.env` or the environment. The
default settings point at throwaway containers. And a guard sits in the
drivers, at the last function before the socket, with an allowlist of one
PostgreSQL and one Redis. It also records every refusal, because
application code may catch the exception and the test would pass. I added
it after a test of mine knocked on the development database: a wrong
default is a design fault, not something to be careful about.

### Gotchas

- A trigger that updates a second table adds a lock you do not see in the
  code. Revoking a consent now locks the repository row, and that changed
  the lock order for everybody.
- `GREATEST` ignores NULL in PostgreSQL, so a first timestamp needs no
  special case.
- Building an engine opens no connection. Asserting its address is safe;
  the first query is not.
- redis-py's asyncio client turns every error of the inner `_connect`
  into a `ConnectionError`. The guard therefore checks in `connect`.
- asyncpg sends `server_settings` after user and database, so a `user` in
  there replaces the one that was checked. The guard checks it too.
- A test helper that takes locks in another order than the application
  creates deadlocks the application does not have.
- Keep the whole output of a failing run. "It failed once" without the
  output cannot be explained afterwards.

## 2026-12-28 - Phase 3.4: pull request events and `skipped_no_consent`

### Built

The worker now has a handler for `pull_request` events. It reviews
nothing. It asks the consent gate whether the event MAY be reviewed, and
records the ones that may not. It calls neither GitHub nor OpenAI.

| Event | Result of the delivery | Row in `review_runs` |
|---|---|---|
| any action but `opened`, `synchronize`, `reopened`, `ready_for_review` | `ignored_action` | none |
| the payload has the wrong shape | `invalid_payload` | none |
| repository unknown, or no longer in the event's installation | `skipped_no_consent` | none |
| no consent that counts for this event | `skipped_no_consent` | `skipped_no_consent` |
| consent, reviews switched off | `skipped_reviews_off` | `skipped_reviews_off` |
| consent, reviews switched on | `not_implemented` | none |

- **`review_runs`** (migration `0009`): repository, installation, delivery
  id (unique), pull request number, status, two times. No title, author,
  branch, commit or code.
- **Consent at both moments.** The consent that counts now must have been
  given strictly before the delivery was first received. Withdrawing and
  consenting again makes a new row with a later time, so it does not cover
  an event that was already waiting.
- **"Allowed" is never stored.** It is true for one moment. The later
  review has to ask the gate again right before each call.
- **Runs stay with the former owner.** Each run keeps the installation it
  was recorded under; a user is shown only runs of the repository's
  present installation.
- **One transaction.** The run, the "processed" mark and the removal of
  the payload are committed together or not at all.

Changed against the plan:

- **A fix outside the step.** The review found that a "removed" event
  that arrives after the "added" that followed it left the old consent
  open. Older than this step, but this handler is the first code that acts
  on a consent. The late event now ends what was agreed before the
  repository came back (`end_consents_from_before_return`).
- `installation-check` has twelve steps instead of ten: two pull request
  events were added.

### Files

| File | Purpose |
|------|---------|
| `backend/src/app/services/pull_requests.py` | New. `PullRequestIntake`: action filter, validation, gate, record. |
| `backend/src/app/models/review_run.py`, `migrations/versions/0009_review_runs.py` | New. The table. |
| `backend/src/app/repositories/review_runs.py` | New. The only module that reads or writes runs. |
| `backend/src/app/repositories/reviews.py`, `consents.py` | `review_gate_for_event`; `granted_before`; `end_consents_from_before_return`. |
| `backend/src/app/services/installations.py` | Late removals end consent. |
| `backend/src/app/services/webhook_processing.py`, `jobs/worker.py`, `github/webhook_payloads.py` | The handler is registered; the worker stops at startup on an unknown text version; `PullRequestEvent` reads three ids. |
| `backend/src/app/services/synthetic.py`, `cli/installation_check.py` | The two new steps, and the clean-up of their runs. |
| `backend/tests/test_review_runs.py`, `test_pull_request_intake.py`, `test_pull_request_races.py` | New: 83, 86 and 40 tests. |
| `backend/tests/support/isolation.py`, `test_isolation_*.py` | The isolation model knows runs; same ten seeds. |
| `README.md` | "Pull request events". |

### How it works

```text
delivery (received_at is stored once and never moves)
  worker, ONE transaction
    lock the delivery
    action not relevant?            -> ignored_action
    three ids readable?       no    -> invalid_payload
    gate, ONE SELECT, no lock:
      repository in this installation now?       no -> skipped_no_consent
      consent open, current text, granted_at < received_at?
                                                 no -> run skipped_no_consent
      switch on?                                 no -> run skipped_reviews_off
                                                yes -> not_implemented
    delivery processed, payload removed
  COMMIT
```

### Key concepts

- **Event time and processing time.** An event is judged by when it
  arrived, not by when the worker got to it. The two can be hours apart.
- **Idempotency by a unique key.** The delivery lock makes duplicates
  rare; the unique `delivery_id` makes them impossible.
- **Snapshot instead of locks.** One statement sees one consistent state.
  The gate takes no lock, so a pull request never makes a person who
  withdraws consent wait.
- **Tenant label on history.** A row that outlives a change of owner needs
  to say whose it was, not only what it is about.
- **No capability, no call.** The handler receives the text version and
  nothing else. Without a client there is nothing to call GitHub with.
- **Data minimisation.** For an event without consent, CodeSage records
  THAT it was skipped and copies nothing out of the repository.

### Decisions

1. **The table now, not in Phase 5.** *Rejected:* only a word on the
   delivery; deliveries are deleted after 30 days.
2. **`skipped_reviews_off` is a status of its own.** *Rejected:* calling
   both "no consent", which would tell an administrator the wrong thing.
3. **Allowed events leave no run.** *Rejected:* a `queued` run that
   nothing processes yet, to be picked up later by a consent of today.
4. **Unknown repositories get no run**: there is no tenant to file it under.
5. **Consent at receipt AND at processing**, strictly older than the
   event. *Rejected:* checking only at processing time.
6. **No commit id stored**, because nothing needs it.
7. **No route yet.** `list_runs` exists and is tested for isolation.
8. **`delivery_id` is not a foreign key**, because the run outlives the
   delivery.

### Multi-agent build and review

Six agents on Opus 5.6, at most two at a time: two builders with separate
files, one integrator, two reviewers who changed nothing, one fixer. One
agent at a time used the test database.

| Finding | Result |
|---|---|
| A late "removed" left the old consent open. | Fixed, with tests that fail without the fix. |
| The guard "nobody queries runs without the tenant filter" missed some ways of writing a query. | Fixed: it reads the syntax tree. |
| README did not say how long runs are kept. | Fixed. |
| Database-level: an `UPDATE` of a run's installation is not refused. | Open, kept by code only. |

### Commands (PowerShell)

```powershell
# Inside backend/. Restart API and worker after the migration.
uv run poe db-upgrade; uv run poe db-current    # 0009 (head)
uv run poe dev                                  # terminal 1
uv run poe worker                               # terminal 2
uv run poe installation-check                   # terminal 3: twelve steps

uv run poe test-up
uv run pytest tests/test_review_runs.py tests/test_pull_request_intake.py tests/test_pull_request_races.py --no-cov -q    # 209 passed
uv run poe lint
uv run poe test-cov                             # 3788 passed, 2 skipped, 98.98%
uv run poe test-down
```

Measured: 3,788 passed, 2 skipped; coverage 98.98% (5,806 statements, 43
missed, 1,030 branches), from three partial runs whose coverage was
combined. Mutation check: 30 of 30 deliberate breakages caught. Smoke test
with real API and worker processes on the test containers: 20 of 20, with
0 outgoing HTTP requests. Manually verified.

### Limitations

These are open. The ones about consent and the sandbox now have a deadline
in PLAN.md, "Mandatory safeguards".

- **Consent version rollback.** If `CONSENT_TEXT_VERSION` goes from `v1`
  to `v2` and back, consents for `v1` that nobody replaced count again.
  The Phase 3.1 entry says going back restores nothing; that is true only
  for repositories where `v2` was accepted.
- **Transfer away and back.** If the "added" of the other installation
  arrives after the return, that event does not end the earlier consent.
- **The switch is checked only at processing time.** An event received
  while reviews were off is allowed if they are on when it is processed.
- **Timestamps before commit.** `granted_at` is read just before the
  consent is committed. An event in between counts as covered.
- **Sandbox approval.** A late "removed" ends the consent but does not
  clear `sandbox_approved`. Nothing can approve or execute yet.
- **Slow recovery after a killed worker.** 219 seconds in the smoke test:
  arq keeps the job marked as running for 160 seconds first.
- **Runs are kept without a time limit** until Phase 12.3.
- An App that is uninstalled and installed again has a new installation
  id, so its earlier runs are not shown to the same owner either.

### Interview Q&A

**Q: Consent is withdrawn and given again while an event waits in the
queue. Is the event reviewed?**
A: No. The gate needs a consent that counts now and is older than the
moment the event arrived. Consenting again creates a new row with a later
time. The arrival time is stored with the delivery and does not change
when the delivery is repeated or retried.

**Q: How do you get exactly one run although GitHub and the queue both
deliver at least once?**
A: Processing is a single database transaction: the run and the
"processed" mark commit together. A crash before the commit leaves
neither, and the delivery is tried again. A second worker waits for the
delivery's lock and then finds it processed. The unique delivery id
is the last line if both of these were to fail.

**Q: A repository is sold. What does the new owner see of its history?**
A: Nothing. GitHub keeps the repository's id, so our row stays the same
and only its installation changes. If a run named only the repository, the
buyer would read the seller's history. Each run therefore keeps its
installation, and the read compares it with the present one.

### Gotchas

- A webhook delivery id shorter than eight characters is refused with 400.
  Made-up ids in a script have to be long enough.
- After a kill, waiting 25 seconds and calling it "not recovered" is a
  mistake in the test. Work out the designed waiting time first.
- Duplicate tests that go through the worker prove the delivery lock, not
  the unique key. The key needs a test of its own.
- `ON CONFLICT DO NOTHING` returns no row. "Nothing inserted" is an
  answer, not an error.
- A stale event can still carry news: "removed" that arrives late changes
  nothing about today, and proves the consent had ended.

## 2026-12-28 - Phase 3 recap

Phase 3 gave repository owners the decision. CodeSage may touch a
repository's code only if an administrator of it, confirmed by GitHub at
that moment, accepted a fixed text, and switched reviews on. Both can be
taken back at once, and everything GitHub reports about a repository
changing hands ends the consent for good. Pull request events are checked
against this and recorded when they may not be reviewed. No review and no
OpenAI call exists yet.

### Technologies and why

No new dependency in the whole phase. Each line: what it is, why it was
chosen, how it works, what it connects to.

**The record of consent (3.1)**

- **Versioned texts in code with golden copies**: what somebody agreed to
  must be provable. A test compares every text word for word with a stored
  copy; a change is a new version. Connects to `CONSENT_TEXT_VERSION`.
- **An append-only history table (`repo_consents`)**: one row per consent,
  ended once and never changed again. Chosen over columns on
  `repositories`, which would forget the past.
- **PostgreSQL triggers**: they refuse deleting or reviving a consent,
  whatever the code does.
- **Partial unique index**: at most one open consent per repository, also
  when two administrators click at the same moment.
- **One definition, `active_consents`**: open, current text, same
  installation, not removed, not suspended, not uninstalled.

**Giving and withdrawing (3.2)**

- **A live check with the user's own token**: the stored role can be up to
  45 minutes old, too old for this decision. GitHub is asked while no
  transaction is open.
- **`LiveAdminProof`**: a sealed object that only the check can create,
  valid 60 seconds, for one user, repository and installation. The data
  layer demands it, so forgetting the check is a type error.
- **Different rules for yes and no**: giving needs GitHub's yes.
  Withdrawing also works during an outage, with a row in `audit_log`. A
  clear no from GitHub is never bypassed.
- **Advisory lock per repository**: giving and withdrawing take turns.
- **`FOR SHARE SKIP LOCKED`**: a person never waits behind an installation
  event; the answer is 409 "try again". That rules out deadlocks.

**The switch and the gate (3.3)**

- **Two separate decisions**: consent allows, the switch starts.
- **`reviews_allowed`, one SQL condition**: computed when asked, never
  stored, used by every list and by the worker.
- **Two more triggers** (migration `0008`): no switch without an open
  consent; ending a consent clears the switch in the same transaction.
- **`reviews_disabled_at`**: tells an older "on" request from a newer "off".
- **A connection guard for the tests**: an allowlist at the database and
  Redis drivers. Tests can reach only the test containers.

**Pull request events (3.4)**

- **`PullRequestIntake`**: a handler that has nothing to call out with.
- **`review_gate_for_event`**: the same gate plus "older than the event".
- **`review_runs`** (migration `0009`): why an event was not reviewed,
  labelled with its tenant, unique per delivery.

**Proving it**

- **Race tests with real commits**, which look at PostgreSQL's own list of
  who waits for whom instead of sleeping.
- **Mutation checks**: 80 of 80 (3.1), 115 of 121 (3.2, 6 without effect),
  95 of 99 (3.3, 4 without effect), 16 of 16 (guard), 30 of 30 (3.4).
- **Independent reviewers** (3.3 safeguards and 3.4): agents that read the
  finished code and change nothing. They found two faults the builders'
  own tests had missed.

### Architecture after this phase

```text
 Browser (administrator)                     GitHub
   | POST/DELETE consent, PUT reviews          |  webhooks (signed)
   v                                           v
 api/routes/consent                       api/routes/webhooks
   |  session, CSRF, require_repo_access       |  stored, received_at
   v                                           v
 services/consents --> admin_check        services/webhook_processing
   |        GitHub: admin now?              |               |
   |        LiveAdminProof                  v               v
   |                                   installations   pull_requests
   v                                   ends consent    asks the gate
 repositories/consents, reviews <-----------+               |
   active_consents  = "has consent"                         |
   reviews_allowed  = consent AND switch  <-----------------+
   |                                                        v
 PostgreSQL                                    repositories/review_runs
   repo_consents     history, triggers           skipped_no_consent
   repositories      reviews_enabled             skipped_reviews_off
   review_runs       per installation
```

- **Layers** are unchanged. Only `repositories/` builds SQL, only
  `app/github/` talks to GitHub.
- **One place per question.** Has consent: `active_consents`. May be
  reviewed: `reviews_allowed`. May this event be reviewed:
  `review_gate_for_event`.
- **Lock order**: advisory lock, installation, repository, consent.
  Persons refuse to wait, events may wait.
- **Routes added**: `GET /api/v1/consent-text`; `GET`, `POST`, `DELETE
  /api/v1/repos/{id}/consent`; `PUT /api/v1/repos/{id}/reviews`.
- **Migrations added**: `0006` to `0009`.

Life of a pull request event today: GitHub sends it, the signature is
checked, the delivery is stored with its arrival time and 202 is returned.
The worker locks the delivery, reads three ids, asks the gate and writes a
run if the answer is no. The payload is removed in the same commit.

### Security notes

- **Off by default.** No row means no consent. No migration, event or
  default creates one.
- **Fail closed.** Unknown repository, unknown text version, no answer
  from GitHub, same instant: the answer is no.
- **Ending is final.** Withdrawal, removal, transfer, suspension and
  uninstall end a consent for good. Coming back needs a new one.
- **Late information cannot undo a decision.** Proofs, enable requests and
  events all carry the time they belong to.
- **Tenants stay apart after a transfer**, for access, consent and runs.
- **Withdrawal stops new processing only.** What was sent to OpenAI cannot
  be recalled. The consent text says so.
- **Nothing about the code is stored or logged**: ids, numbers, words of a
  fixed list.
- **Still local-only**: consent and switch routes until rate limiting
  (Phase 4.5). Real webhook delivery is still disabled.
- **Open gaps** are listed in the 3.4 entry. PLAN.md, "Mandatory
  safeguards", says by when each must be closed. No real review may
  start before the consent gaps are.

### Cost notes

- **Money spent in Phase 3: none.** No paid service, no new dependency.
- **OpenAI: still impossible.** No SDK, no key, `OPENAI_LIVE=false`.
- **GitHub requests**: at most `CONSENT_CHECK_MAX_REQUESTS` (10) per
  consent, withdrawal or switch-on. Switching off and pull request events
  need none.
- **Storage**: consents are kept as proof. Runs only grow until the
  90-day clean-up of Phase 12.3.
- **Test time**: the suite grew from 2,704 to 3,788 tests and takes about
  20 minutes in one run. The isolation suite is the slowest part.

### What I should be able to explain in an interview

1. Why consent and the reviews switch are two decisions.
2. Why the consent text lives in code, and what the golden copy proves.
3. Append-only history versus columns that are overwritten.
4. What the partial unique index and each trigger enforce, and why the
   database repeats rules the code already has.
5. Why "has consent" is one query and not a stored flag.
6. Why GitHub is asked live, and why never inside a transaction.
7. What a capability object is: `LiveAdminProof` next to `RepoGrant`.
8. Why withdrawal works during an outage and consent does not.
9. How a request that was under way is kept from undoing a withdrawal.
10. Advisory lock, `FOR SHARE`, `SKIP LOCKED`: which one is used where.
11. Lock ordering, and how a trigger can change it without being seen.
12. Event time versus processing time, with withdraw and consent again.
13. At-least-once delivery, idempotency, and what one transaction gives.
14. What a worker that is killed leaves behind, and why recovery takes
    minutes.
15. How late and out-of-order events are handled, and which case is open.
16. How a transferred repository could leak history, and what stops it.
17. Why the gate takes no lock, and why "allowed" is never stored.
18. How the handler shows that it makes no outgoing calls.
19. Why tests need an allowlist for connections and not careful defaults.
20. What an independent reviewer found that the author's tests did not.

## 2026-12-29 - Consent remediation: safeguards S1 to S5

Closes the consent gaps listed in the 3.4 entry, before any real review
exists. Branch `feat/consent-remediation`, migration `0010`. No new
dependency, no new setting, no OpenAI call.

### Built

- **S1, consent texts only move forward.** `consent_text_activations` holds
  every version that was put into force; the newest one counts. A person
  activates a text with `uv run poe consent-text-activate vN`, which also
  ends the consents for older texts. A process configured with any other
  version finds no consent and can record none.
- **S2, transfers and events out of order.** Any event that proves a
  repository was away, or the App suspended, ends the consents from before
  it, in whatever order events arrive.
  `repositories.agreements_void_until` keeps that moment.
- **S3 and the event-time part of S4, a snapshot at receipt.** The `INSERT`
  that stores a pull request delivery also stores which consent and which
  switching on of the reviews were in effect.
- **S5, sandbox approval ends like consent**: removal, transfer, suspension
  and uninstall, also when the event is late.
- **Agent strategy** in `CLAUDE.md`: dependency-aware parallel work, one lead
  and at most three subagents, approved tasks only.

### Files

- Migration: `0010_authorization_at_receipt.py`
- New: `models/consent_text_activation.py`,
  `repositories/consent_activations.py`, `services/consent_activation.py`,
  `cli/activate_consent_text.py`
- Changed: `repositories/{consents,reviews,installations,webhook_deliveries}.py`,
  `services/{consents,installations,pull_requests,webhook_deliveries,webhook_processing}.py`,
  `github/webhook_events.py`, `api/deps.py`, `core/{consent_text,errors}.py`,
  `models/{repository,webhook_delivery}.py`
- Tests: `test_consent_activation.py`, `test_authorization_snapshot.py`,
  `test_authorization_events.py`; existing tests adapted
- Docs: `README.md`, `PLAN.md`, `CLAUDE.md`, `.env.example`

### How it works

```text
 pull request event
   | INSERT delivery + consent id + switch-on number   (one statement)
   v
 waiting, retried, delivered again      a trigger keeps the snapshot fixed
   v
 worker asks the gate
   the SAME consent still counts?            no -> skipped_no_consent
   on, with the SAME switch-on number?       no -> skipped_reviews_off
   both                                         -> allowed, for this moment
```

- Withdrawing and consenting again is a new row with a new id. Off and on
  again is a new number, counted by a trigger. So a gap always shows.
- An event of another installation that names a repository, however late,
  proves that the repository was there. It ends what was agreed before the
  event was received, and moves nothing.
- `agreements_void_until` also stops a request that is under way: GitHub's
  answer from before the event cannot become a consent after it.

### Key concepts

- **Snapshot in one statement.** A single SQL statement sees one committed
  state of the database. The event and its authorization are stored together
  or not at all.
- **Identity instead of time.** "The same consent id" needs no clocks.
  Comparing times of two computers needs a margin, and a margin is a guess.
- **Continuity.** Valid then and valid now is not enough. It must be the
  same authorization, without a break.
- **Monotonic state.** A value that only grows cannot be rolled back by a
  wrong setting.
- **Proof of absence.** "Added" for a repository that is here already means
  that it was gone.

### Decisions

- **Snapshot at receipt.** Rejected: only times with a five-second margin. It
  refuses good events and still trusts two clocks. The comparison of times
  stays as a second check.
- **A person activates a text.** Rejected: whichever process starts first
  activates its own version. One wrong setting would retire a text for good.
- **When in doubt, a consent ends.** Rejected: waiting for the event that
  settles it, because it may never come. The price: sometimes an owner has
  to consent again.
- **Triggers repeat the rules** for the snapshot, the counter and the
  activations. Code of an older release does not know the new rules.

### Test results

| Check | Result |
|---|---|
| Tests | 3,963 passed, 2 skipped |
| Coverage | 98.91% (gate 80%) |
| Mutation check | 47 of 47 caught |
| Real API and worker on the test containers | 26 of 26, 0 outgoing requests |
| Lint, mypy strict, pre-commit, secret scan | clean |
| Manual verification | done, all checks passed |

The last full run was stopped once for low memory. Only the missing part was
run again; the numbers are the sum of the parts.

### Independent review

One reviewer read the code without having written it and changed nothing.
Nothing critical or high; five medium and five low findings.

| Finding | Severity | Result |
|---|---|---|
| A consent request under way survived a transfer away and back | medium | fixed: `agreements_void_until` |
| An older release still counted old consents after an activation | medium | fixed: activation ends them |
| Migration down and up put `v1` into force again | medium | fixed: the way down is refused after `v1` |
| Consents the older code had left open | medium | fixed: the migration ends them |
| "removed" and "deleted" of the other owner were ignored | medium | fixed |
| An "unsuspend" alone ended nothing | low | fixed |
| What a snapshot belongs to could be changed with SQL | low | fixed: the trigger covers it |
| Losing a race at activation looked like an outage | low | fixed: a table lock |
| README: "text in force" was missing from the conditions | low | fixed |
| Two installations' events can deadlock | low | open: PostgreSQL stops one, it is retried |

It also named two missing tests; both exist now. The fixes had no second
review. They were checked with new tests and with mutations.

### Remaining limitations

- GitHub does not document which events a transfer sends to the former
  owner. If none is processed, the old consent stays. Step 5.1 starts with a
  real test transfer.
- A very late event of an earlier owner can end a consent of the present one.
- "Received" is the moment CodeSage stores the delivery.
- Deliveries that waited during migration `0010` are skipped.
- An older worker ignores the snapshot. Stop API and worker before migrating.
- Asking the gate before every outside call is built in Phases 5 to 7 (S4).
- Consent given by somebody who later loses `admin` stays until withdrawn.
- Skipped runs are kept until the 90-day clean-up of 12.3 (S6).

### Commands (PowerShell, in `backend`)

```powershell
# Stop the API and the worker first (Ctrl+C).
uv run poe db-upgrade; uv run poe db-current   # 0010 (head)
uv run poe consent-text-activate               # shows both versions
uv run poe installation-check                  # API and worker running
uv run poe test-up; uv run poe test-cov; uv run poe test-down
```

### Interview Q&A

**1. Why store what was authorized when an event arrives? Why not check when
it is processed?**
Between the two, the owner may withdraw and consent again. The later check
would say yes to an event the owner had not covered. With the snapshot the
worker asks for the same consent, not for any consent.

**2. How is the snapshot atomic and immutable?**
Atomic: two subqueries inside the `INSERT` of the delivery, so one statement
and one committed state. Immutable: a trigger refuses changing it, the arrival
time, or what the delivery is about. Retries only read it.

**3. How do you handle events that arrive in the wrong order or never?**
No event undoes a newer one, and every event is also read as evidence. "It
was with someone else" ends earlier agreements even if it comes last. Tests
run the four transfer events in every order and with any of them missing.

### Gotchas

- `granted_at < received_at` is not proof: a consent can carry an earlier
  time and be committed later.
- A `BEFORE` trigger runs before the check constraints and hides their error
  message.
- `GREATEST` in PostgreSQL ignores NULL.
- Dropping a table in a downgrade can also drop a decision.
- `pytest --cov-report=` without `--cov` measures nothing.
- A test that builds its input from today's state cannot test a snapshot.

## 2026-12-29 - Phase 4.1: tables for prices, budgets, reservations, quotas and switches

The tables that have to agree before an OpenAI call is possible. Branch
`feat/budget`, migration `0011`. No new dependency, no new setting, no OpenAI
call, no price entered.

### Built

- **`model_prices`**: what a model costs, from when on. Append-only, entered
  by a person with `uv run poe model-price add`.
- **`budget_periods`**: limit, spent and reserved, for everybody per UTC day
  and month, and per UTC month for each GitHub account.
- **`budget_reservations`**: money set aside for one call, with the exact
  price row, three budget rows and a state.
- **`account_quotas`**: reviews per day and month (enforced in 4.5).
- **`app_settings`**: one row with the switches for AI, sandbox and sign-ups,
  and the emergency stop.
- **`core/money.py`**: exact amounts, rounding and the worst case of a call.

### Files

- `migrations/versions/0011_budget_tables.py`, `core/money.py`
- `models/{model_price,budget_period,budget_reservation,account_quota,app_settings}.py`
- `repositories/{model_prices,budgets,account_quotas,app_settings}.py`,
  `services/model_prices.py`, `cli/model_prices.py`
- Tests: `test_money.py`, `test_model_prices.py`, `test_app_settings.py`,
  `test_budget_periods.py`, `test_budget_reservations.py`,
  `test_account_quotas.py`, `support/budget.py`

### How it works

```text
 price in force x tokens (worst case) = amount to reserve
        |
        v
 spent + reserved + amount <= limit ?     global month, global day, account month
        |
        v
 reserved ---> released          never sent: costs nothing
    |
    v
 dispatched -> settled           sent, cost known
    |
    +--------> settled_unknown   sent, cost unknown: charged in full
```

4.1 builds the tables and their rules. Reserving and settling is 4.2.

PostgreSQL checks what code could forget:

- the price is the one in force, and the amount covers the worst case
- the budgets are those of today, by the database's own clock
- the state only moves forward; an expired reservation is not sent any more
- `reserved` never grows above the limit; a running limit can only be lowered
- at COMMIT every budget equals the sum of its reservations
- the emergency stop refuses every new reservation and every dispatch

### What "one call costs at most $0.0025" means

    12,000 input tokens  x $0.125 per million = $0.0015
     2,000 output tokens x $0.50  per million = $0.0010

- These are CodeSage's own limits per request, not what the model can take.
  GPT-6 Luna takes 922,000 tokens in and 128,000 out (context: 1,050,000).
- $0.125 is the price for writing to the cache, the dearest kind of input. It
  replaces the normal input price of $0.10, it is not added to it.
- 272,000 is a third number: up to there this price holds. Above it OpenAI
  charges double for the whole input and 1.5 times for the output.
- The largest request the model can take would cost up to about $0.33. The
  request limit is what makes a call cheap, not the model.
- It is the price of one call. A run may use 60,000 tokens in and 12,000 out
  in all its calls together: at most $0.0135.
- Reasoning tokens are part of the 2,000 output tokens.

Source: OpenAI's model, pricing and prompt caching pages, read on 2026-12-29.

### Key concepts

- **Decimal and NUMERIC.** Floats cannot hold 0.1. PostgreSQL rounds a value
  with too many places to the nearest one without a word, so rounding is
  done before, on purpose: costs up, limits down.
- **Counter with a condition.** One `UPDATE ... WHERE spent + reserved +
  amount <= limit` decides. Adding up old calls first would let two calls at
  once both see enough money.
- **Write-ahead.** `dispatched` is saved before the request leaves. After a
  crash the state tells whether money may have been spent.
- **Deferred constraint trigger.** It runs at COMMIT, so within a transaction
  counter and reservation may differ for a moment.
- **NaN.** PostgreSQL sorts NaN above every number. `> 0` lets it in, an
  upper bound keeps it out.
- **`FOR SHARE` on the switches.** A stop and a dispatch cannot pass each
  other unseen.

### Decisions

- **Account = GitHub's account id.** Rejected: our installation. Installing
  the App again would open a fresh budget.
- **Counters in rows.** Rejected: a sum over past calls (see above).
- **Prices entered by a person.** Rejected: prices in the migration. They
  would be a guess that looks like a fact.
- **The database checks the books itself.** Rejected: trusting the service of
  4.2 to keep both sides equal. The cost was measured: about 5 ms with 21,500
  reservations.
- **A running limit can be lowered, not raised.** Not in the plan. It lets a
  mistyped limit be corrected at once.

### Test results

| Check | Result |
|---|---|
| Tests | 4,481 passed, 2 skipped |
| Coverage | 98.96% (gate 80%) |
| Mutation check | 84 of 84 caught |
| Migration on the development database | `0011 (head)`, no difference to the models |
| API and worker on the new schema, `installation-check` | 12 of 12, no error logged |
| Lint with security rules, mypy strict, secret scan | clean |

- The manual verification was done by Claude, as the user had asked.
- One mutation survived at first: nothing tested that `model-price` keeps the
  text of a database error to itself. The test exists now.
- The first mutation run was stopped for low memory and left one mutation in
  the source. It was put back and the run finished.

### Independent review

Two rounds by an agent that wrote none of it and changed nothing. Nothing
critical or high. First round (schema): 6 medium, 8 low. Second round (all
code): 8 low. The main ones that were fixed:

- a reservation could exist without being counted in a budget
- yesterday's budget could be used today
- the stop needed three columns to be set; now one is enough
- settling one call and reserving the next in one step could pass the limit

What belongs to later steps is in PLAN.md, 4.2 and 4.3. The last fixes had
no third review; tests and mutations cover them.

### Remaining limitations

- The stop cannot call back a request that has left.
- Nobody can check a typed price against OpenAI's page. The command shows
  what one call would cost, so that a wrong digit is seen.
- Around midnight UTC a reservation can be refused and needs a second try.
- Row triggers do not see `TRUNCATE`.
- Nothing reads `signups_enabled`, `sandbox_enabled` or the quotas yet.

### Commands (PowerShell, in `backend`)

```powershell
# Stop the API and the worker first (Ctrl+C).
uv run poe db-upgrade; uv run poe db-current   # 0011 (head)
uv run poe model-price                         # NONE until a price is entered
uv run poe model-price add --help              # without --yes nothing is written
uv run poe test-up; uv run poe test-cov; uv run poe test-down
```

### Interview Q&A

**1. How do you keep an LLM app from spending more than its budget?**
Before each call the worst case is reserved: measured input and the output
limit, at the dearest rate. The call may only start if it fits into three
budgets at once. Afterwards the reservation is replaced by the real cost.

**2. What happens if the worker crashes in the middle of a call?**
`dispatched` was saved before the request left. A row that is still
`reserved` was never sent and is released. A `dispatched` one may have cost
money, so it is charged in full. Guessing too high only stops us earlier.

**3. Why put these rules into triggers when the service checks them too?**
They hold for every writer: an older release, a script, a mistake in new
code. The service gives good answers, the database makes sure.

### Gotchas

- A mutation run that is killed leaves the mutation behind. Compare with a
  copy before going on.
- A test that needs the database but no database fixture counts as an offline
  test, and can pass there for the wrong reason.
- `now()` is the start of the transaction, `clock_timestamp()` is now.
- Python's clock can be behind the database's: "from now on" is left to the
  database.

## 2026-12-30 - Phase 4.2: reserve, send, settle, clean up

Money is set aside before a call, the call may go out exactly once, and
afterwards the real cost or the worst case is counted. Migration `0012`. No
OpenAI call, no price entered, no new dependency. Nothing uses the services
yet: the client comes in 4.3.

### Built

- **`BudgetGate`**: `reserve` puts the worst case into three budgets or none;
  `dispatch` gives the permission to send, once.
- **`BudgetSettler`**: closes a reservation with the real cost, the worst
  case, or the proof that nothing was sent.
- **Clean-up job**, every minute: closes what a crashed worker left open.
- **`UnsavedAnswers`**: an answer whose cost could not be stored is not
  forgotten, and its process sends nothing until it is stored.
- **Migration `0012`**: the state `not_charged`, the tokens a call used, and a
  trigger that pulls the emergency stop if more was used than reserved.

### Files

- `services/{budget,budget_reserve,budget_settle}.py`,
  `repositories/{budget_reserve,budget_settle}.py`, `jobs/budget.py`
- `core/no_contact.py`, `core/money.py` (`TokenUsage`, `actual_usd`),
  `core/database.py` (idle limit), `repositories/{app_settings,review_runs}.py`
- Tests: `test_budget_{reserve,settle,cleanup,together}.py`,
  `test_actual_cost.py`, `test_no_contact.py`

### How it works

| What happened | State | Cost |
|---|---|---|
| never sent | `released` | 0 |
| the connection was refused, or the name unknown | `not_charged` | 0 |
| answered, with usable numbers | `settled` | real usage, rounded up |
| HTTP error, timeout, lost connection, no usage | `settled_unknown` | in full |
| usage that contradicts itself | `settled_unknown` and stop | in full |
| more used than reserved, in tokens or money | `settled` and stop | real usage |
| worker gone before sending, after 10 minutes | `released` | 0 |
| worker gone after sending, 5 minutes later | `settled_unknown` | in full |

### Key concepts

- **Conditional UPDATE.** "Is there room?" and "take it" are one statement. Two
  calls can never both see the last free money.
- **Lock order.** Reservation, month, day, account, switches. Everybody takes
  them in this order, so nobody waits in a circle.
- **Permission once.** `dispatch` changes `reserved` to `dispatched` and
  answers `GO` only after the COMMIT. The second one finds nothing to change.
- **Proof by type and by origin.** A refused connection proves something only if
  the HTTP library reports it. The same error from PostgreSQL does not.
- **`SKIP LOCKED`.** The clean-up passes by a row somebody is closing.
- **Cancellation is an exception too.** `except BaseException` keeps an answer
  also when the job is cancelled, and raises again.

### Decisions

- **HTTP errors are charged in full.** Rejected: a list of free status codes.
  OpenAI documents none.
- **Too much used means stop.** Rejected: only recording it. The worst case was
  wrong, so the next call is not safe either.
- **A late answer changes no amount.** Rejected: opening the reservation again.
  If it did cost more than is on record, everything stops.
- **Answers are kept in memory.** Rejected: repeating `settle` in a loop. It
  would hold up the job, and a cancelled job would lose the answer.
- **A task per process stores them, not a queue job.** Any worker may take a
  queue job, but only one has this memory.

### Test results

| Check | Result |
|---|---|
| Tests | 4,818 passed, 2 skipped |
| Coverage | 99.02% (gate 80%) |
| Mutation check | 86 mutations; the two that survived led to one new test and one removed line |
| Migration on the development database | `0012 (head)`, no difference to the models |
| API, worker, `installation-check` | healthy and ready, 12 of 12 checks |

- The mutation run was stopped once for low memory and left one mutation in
  the migration. It was put back from the copy and the run went on.
- The full run found a real fault the single files had not shown: the worker
  could hang when it was stopped (see Gotchas).
- One database part failed once with a Redis timeout while the computer was
  overloaded. It passed on its own and in the final run.

### Independent review

Five short rounds by an agent that wrote none of it. Nothing critical or high.
The medium findings, all fixed:

- the proof "never connected" did not recognise the real HTTP client, but did
  accept the error of a database that is down
- a stop could be lost while somebody lifted an earlier one
- an overrun was forgotten if the database failed in that moment, or if the
  worker was stopped

### Remaining limitations

- If a process crashes in the very moment its answer cannot be stored, only
  the log knows the tokens. The clean-up then charges the reserved amount.
- Other worker processes go on until a kept answer is stored.
- If storing fails for a moment twice, the emergency stop goes on although the
  next try might work. A person lifts it.
- All of it is tested with real PostgreSQL, but never with the real OpenAI API.

### Commands (PowerShell, in `backend`)

```powershell
uv run poe db-upgrade; uv run poe db-current   # 0012 (head)
uv run poe test-up
uv run pytest tests/test_budget_together.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. Two workers want the last 10 cents. What happens?**
Both run `UPDATE ... WHERE spent + reserved + amount <= limit`. PostgreSQL lets
one wait for the other and then checks the condition again with the new
numbers. The second one changes no row and is refused.

**2. The request timed out. Why not simply try again?**
A timeout does not say whether the work was done and billed. A second attempt
without a second reservation could spend money nobody counted. So the first is
charged in full, and another attempt needs its own reservation.

**3. How do you test a crash?**
The process is replaced by another service object with its own memory, and the
reservation is moved into the past. What counts is only what is in the
database, exactly as after a real crash.

### Gotchas

- httpcore raises connection errors again `from None`. The reason is then only
  in `__context__`.
- `asyncio.wait_for` in Python 3.11 can swallow a cancellation. In a loop that is
  ended by `cancel()` that means: never. In a small experiment half of all
  cancellations were lost; with `async with asyncio.timeout(...)` none.
- A queue job with `unique=True` runs in one worker, not in each of them.
- A test run killed by a time limit can leave its child process behind, next to
  the following run.

## 2027-01-01 - Phase 4.3: the AI client, with simulated answers

One class is the only door to a language model. Real calls are off and there is
no real provider yet, so every answer is simulated and says so. Migration
`0013`. No OpenAI call was made.

### Built

- **`LlmClient.ask`**: answers, refuses or fails; it never raises what a
  provider raised.
- **`FakeProvider`**: the same made-up answer every time.
- **`may_process_run`**: the question before every outside call for a run.
- **`usage_ledger`**: what kind of call it was and how it went. No content, and no
  money: that is in the reservation, and a copy could only disagree.
- **The consent snapshot on the run**: which consent and which switching on
  allowed it. A trigger keeps it unchangeable.

### Files

- `llm/{client,providers,tokens,types}.py`, `repositories/usage_ledger.py`,
  `repositories/review_runs.py`, `models/{usage_ledger,review_run}.py`
- Tests: `test_llm_{client,tokens}.py`, `test_run_gate.py`, `test_usage_ledger.py`

### How it works

```text
both switches on? -> may the run go on? -> measure -> room in the run?
  -> reserve -> the first two again -> dispatch -> send ONCE -> settle -> ledger
```

Before `dispatch` every way out releases the reservation. After it, every way
out settles it, also when the job is cancelled.

### Key concepts

- **Both switches or nothing.** `OPENAI_LIVE` (operator) and `ai_enabled`
  (administrator) must both be on. Otherwise the answer is simulated.
- **Ask late.** Consent is asked again after the reservation, because reserving
  can take time and consent can end in it.
- **Upper bound instead of a guess.** A token stands for at least one byte, so a
  text never has more tokens than bytes.

### Decisions

- **Count bytes.** Rejected: tiktoken. It needs the vocabulary of exactly this
  model and downloads it. The price: a call holds about a third of the code its
  limit suggests.
- **With both switches on and no provider: refuse.** Rejected: simulate. A made-up
  review could be taken for a real one.
- **The client looks consent up from the run id.** Rejected: a flag from the
  caller, which could be wrong or old.

### Commands (PowerShell, in `backend`)

```powershell
uv run poe test-up
uv run pytest tests/test_llm_client.py tests/test_run_gate.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. How do you make sure no code goes to OpenAI without consent?**
There is one client, and it asks the database itself, twice: at the start and
right before sending. The run carries the consent it was created with, so a
consent given later does not cover it.

**2. What happens if the job is cancelled during the call?**
The request may have been billed. So it is charged in full, recorded, and only
then does the cancellation go on.

**3. Why is the simulated answer no default for errors?**
Because then a failure would look like a review. Simulation happens only
when AI is switched off, and the answer carries `simulated=True`.

### Gotchas

- A lock in one transaction and the work in another needs two connections. Many
  at once can use up the pool and wait for each other, so a process does one such
  pair at a time.
- Uninstalling a package while tests run can leave it half removed on Windows.
  Change the lock file with `--no-sync` and sync afterwards.

## 2027-01-01 - Phase 4.4: fifty at once, ten fit

The gate before any real call. Five "workers" with ten connections each start
fifty reservations behind one lock, against a budget for ten.

- Result for the day, the month and the account budget: exactly 10 succeed, 40
  are refused, and the books show exactly the limit.
- A watcher reads the books all the time and never sees more than the limit.
- After the ten are settled for half the price, exactly five more fit.
- File: `tests/test_budget_fifty.py`. Decision: separate connection pools.
  Rejected: one pool, because then calls would wait for a connection and not
  compete in PostgreSQL.

### Interview Q&A

**1. Why is this test believable?** All fifty wait in PostgreSQL behind one lock
before the first may go on. The test checks that they do.

**2. What would fail without the conditional UPDATE?** Reading first and writing
later: several calls see the same free money and all take it.

**3. Is the CHECK in the table not enough?** It is the second wall. It turns too
much into an error; the conditional UPDATE turns it into a clean "no".

## 2027-01-01 - Phase 4.5: review quotas and rate limits

Two limits that money does not cover: how many reviews an account gets, and how
many requests somebody may send.

### Built

- **Quota**: 10 reviews per UTC day and 30 per month for each GitHub account,
  unless `account_quotas` says otherwise.
- **The comment**: a blocked pull request is told politely, at most once a day.
- **Rate limits** for every route, counted in Redis.

### Files

- `services/{review_quota,quota_notice,run_follow_up}.py`,
  `repositories/review_intake.py`, `github/comments.py`, `jobs/quota_notice.py`
- `api/rate_limits.py`, `services/pull_requests.py`, `jobs/{webhooks,worker}.py`
- Tests: `test_review_quota`, `test_quota_notice`, `test_quota_flow`,
  `test_github_comments`, `test_rate_limits`

### How it works

An allowed event now leaves a run: `queued`, or `quota_blocked`. Counting and
writing happen while the account has its turn (an advisory lock), so fifty
events at once get exactly what is left. After the COMMIT the webhook job
queues the comment. The comment job asks for consent, gets a token, asks again,
claims the comment in the database and then posts it once.

### Key concepts

- **Claim, then act.** After a timeout nobody knows whether a comment is there.
  The claim makes sure there are never two.
- **Sliding window.** The last minute is weighted, so nobody gets double the
  amount around the full minute.
- **HMAC instead of a hash.** There are only four billion IPv4 addresses; a plain
  hash of one is quickly guessed.

### Decisions

- **`limits.aio`.** Rejected: slowapi, as planned. It calls Redis blocking, and
  while one request waits, all of them wait.
- **Redis down: most things go on.** Rejected: refuse everything. Withdrawing
  consent must never depend on Redis.
- **Trust no `X-Forwarded-For`.** Uvicorn would believe it from this machine;
  that is now off. Sign-in stays local until Caddy is named in Phase 13.

### Test results (4.3 to 4.5)

| Check | Result |
|---|---|
| Tests | 5,213 passed, 2 skipped |
| Coverage | 99.08% (gate 80%) |
| Mutation check | 60 mutations, 59 caught after three new tests; the last one is a second wall that cannot be reached today |
| Migration `0013` on the development database | `0013 (head)`, no difference to the models |
| API and worker | healthy, ready, 12 of 12 installation checks |
| Rate limit on the running server | 120 answers, then 429; a forged `X-Forwarded-For` changes nothing |

**Independent review** of the client and the quota by an agent that wrote neither:
nothing critical, high or medium. It cancelled the client at each of some 80
waiting points, and the books were right every time. Three low findings are
fixed: usage of an unknown type, half characters in a text, and a cut-off answer
without text. The fourth is the quota of public repositories below.

### Remaining limitations

- **Your step:** the GitHub App needs the permission "Pull requests: Read and
  write" before a comment can be posted. Never tried against the real GitHub.
- Queued runs wait: the pipeline that works on them is Phase 5 and 6.
- On a public repository anyone can open a pull request and so use up its owner's
  quota. Accepted for the demo; a count per author would be the next step.
- Several GitHub accounts have several quotas. The global budget is the limit
  for that.
- A JSON body is read before the rate limit is asked. In PLAN 12.2.

### Commands (PowerShell, in `backend`)

```powershell
uv run poe test-up
uv run pytest tests/test_quota_flow.py tests/test_rate_limits.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. Budget, quota, rate limit: why three?**
The budget limits money, the quota limits how much one account gets of it, and
the rate limit protects the server. A request can be fine for two and not for
the third.

**2. Why answer 404 and not 429 on admin routes?**
A 429 would tell a stranger that the route exists.

**3. How is the quota safe with several workers?**
The lock is in PostgreSQL, not in the process. And the count comes in a later
statement than the lock, so it sees what the one before has committed.

### Gotchas

- A notice job queued before the COMMIT finds no run.
- GitHub never repeats a webhook that got a 429, so that limit is very high.

## 2027-01-01 - Phase 4 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| PostgreSQL `NUMERIC` | money needs exact numbers | 8 decimals, rounded against us |
| Conditional `UPDATE` | no overspending | room is checked and taken in one statement |
| Triggers and CHECKs | rules that no code can skip | books balance, history stays, overrun stops AI |
| Advisory locks | a turn for something without a row | account quota, tokens of a run |
| arq cron | clean-up after crashes | every minute, one worker |
| `limits.aio` and Redis | shared request counters | one Lua script checks and counts |

**Architecture after this phase**

```text
pull request event -> consent gate -> quota -> run "queued"   (Phase 5 goes on here)
                                            -> run "quota_blocked" -> one comment
LlmClient -> switches, consent -> BudgetGate -> provider -> BudgetSettler -> ledger
```

**Security notes:** consent is looked up by the client itself and the run carries
its own proof. Nothing that is sent or answered is logged or stored.

**Cost notes:** limits $0.40 a day, $4.00 a month, $0.50 per account and month. One
call costs $0.0025 at most, one run $0.0135. Spent so far: nothing.

**What I should be able to explain in an interview**

- why a reservation comes before a call, and what each of its states means
- why an HTTP error is charged in full
- how fifty calls at once can never take more than ten places
- what happens to the money if a worker crashes at any step
- why there are three kinds of limits

## 2027-01-01 - Phase 5 (5.1 to 5.4): reading a pull request safely

### Built

- A queued run is now worked through: taken, read from GitHub, reduced to what may
  be looked at, handed to a reviewer, ended. There is no reviewer before Phase 6, so
  a run ends as `failed / no_reviewer` and **no code is fetched yet**.
- A new push ends the open runs of the same pull request (`superseded`).
- Diff parsing, file filters, size limits, redaction, and the few lines around each
  change that are worth sending.

### Files

- `app/review/`: `diff.py`, `filters.py`, `redaction.py`, `assigned_strings.py`,
  `context.py` (pure functions)
- `app/github/pulls.py`: the only code that reads a pull request
- `app/services/pull_reader.py`, `app/services/run_processing.py`,
  `app/repositories/run_processing.py`, `app/jobs/reviews.py`,
  `app/jobs/review_worker.py`
- migration `0014`, table `pull_requests`

### How it works

```text
webhook -> run "queued" -> job -> take the run (one UPDATE)
   ask permission -> token (this repository, read only)
   ask permission -> pull request -> ask -> list of files
   filters and size limits -> ask -> file 1 -> ask -> file 2 ...
   patch + file -> changed lines and a few around them -> without secrets
   -> reviewer -> completed | not_reviewed | failed | superseded
```

**Permission is asked before every request**, with one function (`may_process_run`), also
between two pages of a list. Consent withdrawn between two files: the second one is
never fetched. A newer push
changes the state of the run, and the same question notices it.

**A symlink could have leaked a secret.** GitHub's "contents" address follows
symlinks, so `notes.py -> .env` would have returned the `.env`. The client walks the
git tree instead and reads the file by its hash; a symlink is seen as one.

**Redaction has two parts.** Patterns find keys by their shape (GitHub, OpenAI, AWS,
...). A small scanner finds strings that are given to a name like `password`. It is no
Python parser: those fail on broken files. Line numbers never change, because a
comment has to land on the right line.

### Key concepts

- **Atomic claim:** `UPDATE ... WHERE status = 'queued' RETURNING`. Of five workers,
  one gets a row.
- **State machine in the database:** a trigger lets a run only go forward.
- **Untrusted input:** patches, names and texts are written by strangers. Everything
  has a limit, and what contradicts itself is rejected.
- **Cancellation:** a stopped worker still writes the end of its run
  (`asyncio.shield`); what even that misses, a sweep ends after 20 minutes.

### Decisions

- **Ask GitHub for the commits, do not take them from the event.** An event can be
  late; the review should be about the code of now. *Rejected:* storing the payload.
- **Reviews have a worker process and a queue of their own**, two at once. *Rejected:* one
  worker for everything. arq blocks the job of a killed worker for as long as its
  longest job may take: webhooks would have waited 16 minutes. The budget clean-up moved
  there too, since only reviews spend money.
- **Every started run counts toward the quota**, also if there was nothing to review.
  *Rejected:* giving it back; then anybody could make CodeSage read pull requests
  without an end.
- **No retries.** The next push makes a new run. Retries come with Phase 12.
- **Redaction will miss some secrets, and that is written down** in `redaction.py`
  (a password in a sentence, for example). Consent and the file filters are the other
  two walls.

### Commands (PowerShell)

```powershell
cd backend
uv run poe db-upgrade
uv run pytest tests/test_review_redaction.py tests/test_review_diff.py --no-cov
uv run poe test-up
uv run pytest tests/test_run_processing.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. How do you make sure no secret reaches the model?**
Files with secret names are never read. In the others, known key shapes and values
given to secret names are replaced before the text leaves the machine. Only a few
lines around each change are sent. No search of this kind is complete, and the
limits are written down.

**2. Two workers get the same job. What happens?**
Both run the same conditional UPDATE. PostgreSQL lets one change the row; the other
one gets nothing back and stops.

**3. What if the consent ends in the middle of a review?**
The question is asked again before every call. The run ends as `not_authorized`, and
nothing more is fetched or sent.

### Gotchas

- **A new package changed another one.** The OpenAI SDK brings `httpx2`, and githubkit
  takes that by itself if it is there. The mocks only know `httpx`, so two test runs
  reached the real GitHub, with dummy credentials. Now the library is fixed in
  `app/github/__init__.py`, and `tests/support/network_guard.py` refuses every
  connection to another machine, whatever library is used.
- CI took almost 14 of its 15 minutes. The tests now run in four parts side by side.
  A job that `needs` a failed one is *skipped*, and a skipped check looks green, so
  the last job always runs and asks for the result first.

### Not verified

- The real GitHub. Everything here was tested with simulated answers.
- 5.1 starts with a real transfer of a repository, to see which events GitHub sends.
  That needs the owner: a second account, webhook delivery, and the App permissions
  "Contents: Read-only" and "Pull requests: Read and write".

### Test results

| Check | Result |
|---|---|
| Tests | 6,214 passed, 2 skipped |
| Coverage | 99.18% (gate 80%) |
| Mutation check | 27 mutations, 26 caught after three new tests; the last one is a second wall behind the question for permission |
| Migration `0014` on the development database | `0014 (head)`, no difference to the models |
| API and both workers | healthy, ready, 12 of 12 installation checks |
| Price in force | none, so no real call is possible |

**Independent review** by an agent that wrote none of it: nothing high, three medium
and three low findings, all fixed. The main ones: permission is now asked before every
single request to GitHub, reviews have a worker of their own, and runs that waited too
long no longer count toward the quota.

- One test failed in a full run on a busy machine: Redis took longer than a second, and
  the rate limiter then lets a request pass, as planned. That test is about the exact
  count, so it now gives Redis more time. The one-second rule has its own tests.
- Still open: a worker that writes its log to a file on Windows loses the lines with
  arrows in them. The fix comes with Phase 6.

## 2027-01-01 - Phase 5 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| `unidiff` | reading patches by hand goes wrong in the corners | parsed, then checked against GitHub's own counts |
| `detect-secrets` | known plugins for random looking strings | one of three searches in `redaction.py` |
| GitHub git trees and blobs | exact content, no symlinks followed | folder by folder, then the file by its hash |
| arq job and sweep | work that survives a lost queue | the queue holds an id, PostgreSQL the truth |
| Audit hook (PEP 578) | no test leaves this machine | Python reports every connection, the guard refuses |

**Architecture after this phase**

```text
app/jobs/reviews.py -> RunProcessor -> PullReader -> app/github/pulls.py
                            |              +-> app/review/* (pure)
                            +-> Reviewer (Phase 6)
```

**Security notes:** least token (one repository, read only), permission before every
call, nothing of the code stored or logged.

**Cost notes:** nothing of this costs money. It limits what Phase 6 can spend: at most
20 files and 1,000 changed lines.

**What I should be able to explain in an interview**

- why a queued run is no permission
- how line numbers stay right through redaction
- why the size of a pull request is limited, and by what
- what a state machine in the database protects against

## 2027-01-01 - Phase 6 (6.1 to 6.5): the review agent

### Built

- A review: ruff and bandit read the changed files, the model reviews them with five
  tools, one list comes out of both and is stored.
- The provider for OpenAI's Responses API, behind the budget guards of Phase 4. It has
  **never been called**: `OPENAI_LIVE=false`, no price, no key.
- Ten prompt-injection cases, the trace of every tool call, and the deletion of stored
  code after 30 days (from 12.3: it had to exist before a real call is possible).

### Files

- `app/llm/openai_provider.py`, `wire.py`: the one place that knows the SDK
- `app/review/agent.py`: the loop; `tools.py`, `static_analysis.py`, `merge.py`,
  `findings.py`
- `app/services/reviewer.py`: puts them together and stores
- `app/models/finding.py`, `tool_call.py`, migration `0015`
- `app/services/retention.py`, `app/jobs/retention.py`
- `app/llm/tracing.py`: numbers of each call to Langfuse, if it is set up

### How it works

```text
changed files -> groups that fit into one call
   each group:  question + tools -> answer?  -> findings
                     ^              tool call -> run it, ask again
   findings of the model + ruff + bandit -> merge -> at most 15 -> stored
```

**The room is shared out first.** A run has 60,000 input and 12,000 output tokens, and
every call carries its whole conversation again. A tool may only be used while an answer
about this group and all later groups still fit. What gets no room is counted
(`files_left_out`), never passed over in silence.

**An answer is not trusted.** It has to be JSON of our schema. Each finding has to name
a file and lines that are in the change; otherwise that one is dropped.

**A simulated answer is no review.** With the AI switched off, a stand-in answers. The run
then ends as `ai_off` and stores nothing.

### Key concepts

- **Agent loop:** the model does not run anything. It asks for a tool by name, our code
  decides, runs it, and asks again with the result.
- **Structured output:** the schema goes into the request; the answer is validated again.
- **Prompt injection:** text in the code that gives orders. The tests let the model OBEY
  such orders, and check that nothing comes of it.
- **Worst case as the measure:** one token per byte. Too much is refused, never too little
  reserved.

### Decisions

- **No tool can write, approve, merge or open a connection.** *Rejected:* telling the
  model not to. Instructions are a request, missing tools are a fact.
- **Every file is worth more than a tool.** *Rejected:* letting the model read as it
  likes; the first file would use up the budget.
- **ruff and bandit with their own fixed rules,** not with the configuration of the
  repository: that is a stranger's file.
- **Without one reviewed file there is no review,** whatever ruff has found. *Rejected:*
  storing that alone; it would look like a review.
- **Langfuse gets numbers only**, never text or names, and **through one small request of
  our own.** *Rejected:* its SDK. It starts threads, reads many environment variables
  and registers itself for the whole process, so other libraries could report there too.

### Commands (PowerShell)

```powershell
cd backend
uv run poe db-upgrade
uv run pytest tests/test_review_agent.py tests/test_prompt_injection.py --no-cov
uv run poe test-up
uv run pytest tests/test_reviewer.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. How do you protect an agent against prompt injection?**
Assume that it works. The code is marked as data, but what counts is what the agent can
do: read a few files of this repository, without secrets, and return a list that is
checked. The worst result is a wrong comment.

**2. How do you keep the cost of an agent under control?**
Each call is measured and reserved before it is sent. The number of calls and tokens of a
run is fixed, and the loop plans so that every file gets its share.

**3. Why ruff and bandit next to a model?**
They are free, fast and the same every time. The model sees what they found and adds what
needs understanding. If both say the same, it is shown once.

### Gotchas

- OpenAI sends the reasoning of earlier steps encrypted. Its length says nothing about
  its tokens, so it is counted twice. Long conversations reach 12,000 quickly: in
  practice one or two tool calls per group.
- A strict schema needs `extra="forbid"` and no default values. Otherwise OpenAI refuses
  the request, and our guard charges the worst case for it.
- **Hidden code could have looked reviewed.** A change with no room in the question, or a
  line above 4,000 characters, was not shown to the model, but its file counted as
  covered. An independent review found the first, a test that "failed for no reason" the
  second. Such a file now counts as left out, and the model is told about it.
- PostgreSQL quotes the whole row in the error of a broken CHECK. Only the kind of an
  error may be logged.

### Not verified

- Langfuse: tested against a stand-in only.
- **No real model has reviewed anything.** Whether the findings are good is a question
  for the evals (Phase 10), and needs the owner: key, price, both switches.

### Test results

| Check | Result |
|---|---|
| Tests | 6,939 passed, 2 skipped |
| Coverage | 99.20% (gate 80%) |
| Mutation check | 22 mutations, 21 caught; the last one changes nothing today: a simulated answer never asks for a tool |
| Migration `0015` on the development database | `0015 (head)`, no difference to the models |
| API and both workers | healthy, ready, 12 of 12 installation checks, no lost log lines |
| Real calls to OpenAI | none; no price in force |

**Independent review** of the ways to spend money and to leak text, by an agent that wrote
none of it: nothing found there. It did find the hidden-code problem above (high), fixed.
A second review, of the traces: a paid answer could have waited long for the cost to show
in the trace. Now it waits two seconds at most.

## 2027-01-01 - Phase 6 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| OpenAI Responses API | tools and JSON output in one interface | `store=False`: OpenAI keeps no conversation |
| Pydantic | one model makes the schema and checks the answer | for the output and the input of each tool |
| ruff, bandit | known problems, without cost | run as processes, on copies, with fixed rules |
| Langfuse | what did which call cost, how long | numbers only, off by default |

**Architecture after this phase**

```text
RunProcessor -> AiReviewer -> ReviewAgent -> LlmClient -> budget -> provider
                    |             +-> Toolbox (read only)
                    +-> ruff, bandit -> merge -> findings, tool_calls
```

**Security notes:** the SDK is imported in one file, the provider is built in one place, and
tests fail if that changes. Logs and traces hold ids, numbers and fixed words.

**Cost notes:** nothing was spent. A run can cost at most what 60,000 input and 12,000
output tokens cost at the price the owner enters.

**What I should be able to explain in an interview**

- the loop of an agent, step by step, and who decides what
- why a tool that does not exist is safer than one that is forbidden
- how the worst case of a call is known before it is sent
- what "simulated" means, and how it is kept apart from a real review

## 2027-01-01 - Phase 7 (7.1, 7.2): the review on GitHub

### Built

- A finished review is shown on GitHub: a check run, one summary, and comments at the
  lines. **Tested with simulated answers only; nothing was ever posted.**
- What was said before on the same pull request is not said again.
- Two parts of later phases, because they live in the same files: limits of GitHub and
  the size limit for requests (12.2), and reading runs over the API (for 11.3).

### Files

- `app/review/render.py`: makes the text. `app/github/reviews.py`: sends it.
  `app/services/publisher.py`: the order of the steps
- `app/github/rate_limit.py`: what is a limit, what is a refusal, and until when to wait
- `app/core/body_limit.py`: refuses large requests before they are read
- `app/api/routes/runs.py`, `app/services/run_views.py`: runs, findings, tool calls, usage

### How it works

```text
review stored -> check run with its result -> summary -> comments at lines
                     each step asks first: still allowed?
```

- The check is green only if everything was looked at, no result got lost and there is
  not one finding. Otherwise it is neutral. It never blocks a merge by itself.
- Each comment carries a fingerprint that cannot be seen. Before posting, our own earlier
  comments are read and compared. Comments of other people with such a mark do not count.
- If a step fails, the run ends as `not_published`. The findings are stored.

**A 403 has two meanings.** "You may not" ends an access. "Too many requests" does not.
GitHub uses the same number for both, so the headers and the first words decide. In doubt
it is a refusal.

### Key concepts

- **Check run:** a result at a commit, with its own state. A comment is only text.
- **Secondary rate limit:** GitHub also limits how fast one asks, without saying the
  number. It answers with `retry-after`.
- **Fingerprint:** a hash of the file, the kind of problem and the text of the line. The
  same problem has the same one, also after the lines have moved.

### Decisions

- **The text of the model is never Markdown.** Links, images and @names in it are
  written so that GitHub shows them as plain characters. *Rejected:* removing "bad"
  Markdown; there is always one more form.
- **A suggestion is shown exactly or not at all.** One click makes it code.
- **Writes are never repeated.** After a timeout nobody knows whether the comment is there.
  *Rejected:* trying again; the worst case is the same comment twice.
- **One memory of limits for all processes**, in Redis. If Redis is down, work goes on.
- **Anybody who may read a repository sees its runs and their cost.** One permission in
  `run_views.py` would change that.

### Commands (PowerShell)

```powershell
cd backend
uv run pytest tests/test_review_render.py tests/test_github_reviews.py tests/test_body_limit.py --no-cov
uv run poe test-up
uv run pytest tests/test_publisher.py tests/test_runs_api.py --no-cov
uv run poe test-down
```

### Interview Q&A

**1. Why is the output of the model dangerous?**
It has read the code of a stranger, and it appears under our name. A link or an @name in
it would be an attack on the readers. So it is treated like input from outside.

**2. How do you avoid the same comment twice?**
With a fingerprint in each comment, compared with our own earlier ones, and by never
repeating a write whose result is unknown.

**3. How do you keep one customer from seeing the runs of another?**
Every read starts with the same statement, `runs_of_grant`: this user, this repository,
and the installation that owns it today. A guessed number gives 404.

### Gotchas

- A review could be green although something was hidden from it, for example behind
  `# @generated` or in a folder called `vendor`. Now only files that are no Python, were
  removed, or did not change may be passed over in a green check.
- `scope["path"]` contains the prefix an app is served under. The size limit compared it
  with a fixed path and would have refused large webhooks behind a prefix.

### Not verified

- **On a real pull request:** whether GitHub accepts the sizes, the comment lines and the
  character without a width. The App also needs "Checks: Read and write".

### Test results

| Check | Result |
|---|---|
| Tests | full run: 7,486 passed, 2 skipped. Two more were added after it and pass |
| Coverage | 99.26% (gate 80%) |
| Mutation check | 17 mutations, 15 caught at first. The two others showed that no test looked at rate limits while publishing. With the two new tests all 17 are caught |
| Migration | none in this phase |
| API and both workers | healthy, ready, 12 of 12 installation checks |
| Real requests that post something | none |

**Independent review** of publishing, limits and the run API, by agents that wrote none of
it: a green check for an incomplete review (fixed, see Gotchas) and the size limit behind a
prefix (fixed). Left as it is: one entry for the App's own requests is shared by all
customers, because GitHub counts them together as well.

## 2027-01-01 - Phase 7 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| Checks API | a result at the commit, visible in the merge box | success or neutral, never failure |
| Reviews API | many comments in one notification | one request with all comments |
| Redis | limits shared by all processes | one entry per installation, at most one hour |

**Architecture after this phase**

```text
RunProcessor -> AiReviewer -> findings -> Publisher -> render -> GitHubReviews -> GitHub
API: /repos/{id}/runs -> RunViewService -> runs_of_grant -> database
```

**Security notes:** text of the model is escaped, hidden characters are removed, a simulated
result is never published, and permission is asked between the steps.

**Cost notes:** none. GitHub's API is free, and no model was called.

**What I should be able to explain in an interview**

- what a check run is, and why ours never fails a pull request
- how a limit and a refusal are told apart, and why it matters for access
- why the answer of a model is untrusted input

## 2027-01-01 - Phase 8 (8.1, 8.2): tests written by the model

### Built

- After a finished review the model can write one pytest file for each changed public
  function. **Switched off by default, and tested with simulated answers only.**
- Every answer goes through a validator. What passes is stored, and nothing is run.
  Running them is Phase 9.

### Files

- `app/testgen/targets.py`: for which functions, and what the model sees of them
- `app/testgen/generate.py`: one question for each function
- `app/testgen/validator.py`: what a test may contain
- `app/services/test_writing.py`: order, limits, permission, storing
- `app/models/generated_test.py`, `app/repositories/generated_tests.py`, migration `0016`

### How it works

```text
review shown on GitHub -> changed functions (at most 5) -> one call each -> validator
                       -> secrets removed -> stored as `generated`, or why there is none
```

- It comes last, in the time and the tokens that the review has left. Whatever goes wrong
  here, the review stays finished.
- Permission is asked before each function and once more before storing. If it has ended,
  nothing is stored.
- The code is deleted after 30 days. Its hash stays.

### Key concepts

- **AST:** the tree Python makes of a text before running it. Here the text is only read.
  It is never imported, compiled or run.
- **Allowlist:** a list of what is allowed. Everything else is refused, also what nobody
  has thought of.

### Decisions

- **Imports are allowed name by name.** *Rejected:* a list of forbidden modules. A harmless
  module leads to others: `json.codecs.open` is `open`.
- **The validator is the first wall, not the real one.** It cannot see what the tested
  function itself does. The real wall is the sandbox.
- **Off by default.** It can be up to five more paid calls for one review.
- **One simulated answer makes the whole set simulated.** Half a real result would look
  like a whole one.

### Commands (PowerShell)

```powershell
cd backend
uv run pytest tests/test_testgen_targets.py tests/test_testgen_validator.py --no-cov
uv run poe db-upgrade     # 0016, with API and workers stopped
```

### Interview Q&A

**1. Is a validator with `ast` enough to run code of a model safely?**
No. Python can hide almost anything until it runs, and the function under test is code of
a stranger too. The validator stops the usual mistakes. The sandbox has to hold when the
validator does not.

**2. What happens to the budget?**
The tests use what the review has left of the same run. The database says how much that
is, so a call whose usage is unknown counts in full.

**3. Why store why there is no test?**
Otherwise "no test" could mean refused, out of money or forgotten. Each has another answer.

### Gotchas

- Two functions with the same name in one file: Python keeps the last, so the line of the
  last one is stored.
- The secrets are removed from the written test as well. The model saw none, but it can
  make one up.

### Test results

| Check | Result |
|---|---|
| Tests | 7,908 passed, 2 skipped |
| Coverage | 99.32% (gate 80%) |
| Mutation check | 18 of 18 caught |
| Migration `0016` on the development database | `0016 (head)`, no difference to the models |
| API and both workers | healthy, ready, 12 of 12 installation checks |
| Real calls to OpenAI | none |

In the first full run one test did not start: the test Redis did not answer in time on a
busy machine. That part was repeated as a whole and passed.

## 2027-01-01 - Phase 8 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| `ast` | part of Python, reads without running | finds the functions, checks the tests |
| Structured output | the answer has a fixed shape | one file of code, or a reason why not |

**Architecture after this phase**

```text
RunProcessor -> review -> publish -> AiTestWriter -> testgen -> generated_tests
```

**Security notes:** code of a stranger is data in the question and in the answer. Nothing
generated is run, published or committed.

**Cost notes:** none so far. Switched on, it stays within the limits of the run and of all
three budgets.

**What I should be able to explain in an interview**

- why a list of allowed names is better than a list of forbidden ones
- what the validator cannot see, with an example
- why the tests come after the review and not before

## 2027-01-01 - Phase 10 (10.1 to 10.3): how good is a review?

### Built

- 22 small changes with known mistakes, a program that runs the review on them, and the
  arithmetic.
- Measured: ruff and bandit alone. **The model is not measured**, because that costs money.

### Files

- `evals/cases.json`, `evals/cases/`: the changes and what a good review finds
- `evals/metrics.py`: only arithmetic. `evals/run_evals.py`: runs and stores
- `evals/live.py`: the same with the real model, through the normal budget guards
- `evals/results/`: one file for each run. `backend/tests/test_evals.py`

### How it works

```text
case (before, after) -> the real review code -> findings -> compared with what is known
                     -> results file with the commit -> table for the README
```

A finding counts if the file and the kind fit and it begins at most 3 lines away.

### Key concepts

- **Recall:** of all mistakes, how many were found. **Precision:** of all findings, how many
  were right. One is easy to raise at the cost of the other, so both are always shown.
- **Confidence interval:** what the true value may be. 6 of 7 is 86%, but with so few cases
  anything from 49% to 97% would fit.

### Decisions

- **Five clean changes and two with orders to the model are part of it.** Without clean
  ones a reviewer that always complains would look good.
- **Simulated results can never get into the README.** `table` refuses them.
- **The Wilson interval.** *Rejected:* value plus or minus an error. For 3 of 3 that says
  "100%, for sure".
- **Cases in the repository.** *Rejected for now:* real pull requests on GitHub. They would
  measure the same code and need keys.

### Commands (PowerShell)

```powershell
cd backend
uv run python ../evals/run_evals.py static
uv run pytest tests/test_evals.py --no-cov
```

### Interview Q&A

**1. How do you know that your AI reviewer is any good?**
I do not yet, and I can say what is missing. The cases and the program are there, and the
line to beat is measured: 35% of the mistakes without any AI.

**2. Why is 86% precision not impressive here?**
It is 6 of 7. The interval starts at 49%. And linters only report what they are sure about:
they missed 11 of 17.

**3. What does your metric not see?**
Whether the sentence is right. Place and kind are checked. A person has to read the rest.

### Gotchas

- The result has to name the code that was measured. So the program was committed first
  and the measurement second. The commit is one of the branch `feat/evals`.

### Test results

| Check | Result |
|---|---|
| Tests of the evaluation | 48 passed |
| Mutation check | 9 of 9 caught |
| Real calls to OpenAI | none |

The full suite runs in CI for this phase: no code of the application was changed.

## 2027-01-01 - Phase 10 recap

**Technologies and why:** only Python. The evaluation uses the same code as a real review, so
it measures what users would get.

**Architecture after this phase:** `evals/` stands beside the application and imports it. The
application does not know it.

**Security notes:** the cases hold no real secret. What looks like one is put together when
they are read. **Cost notes:** none. The real runs go through the same three budgets.

**What I should be able to explain in an interview**

- precision, recall, and why both are needed
- why a small sample needs an interval
- why invented numbers cannot get into the README

## 2027-01-01 - Phase 9 (9.1 to 9.6): the sandbox, and the rest of the server

### Built

- Generated tests can run in a sandbox. **Switched off, and no repository is approved.**
- The admin API (server side of 11.4): switches, budgets, quotas, approvals, emergency stop
- Asking for a review again (12.1), own usage (11.4), deletion of skipped runs after 90 days
  (S6, 12.3)
- Not built: the follow-up pull request with kept tests (part of 9.5)

### Files

- `sandbox-image/`, `egress-proxy/`: the two images. `infra/sandbox-firewall.sh`: for the VM
- `app/sandbox/`: what runs how. `specs.py` has every flag of both containers
- `app/services/sandbox_runs.py`, `app/jobs/sandbox_worker.py`: who may run, and when
- `app/services/admin_actions.py`, `app/services/rerun.py`, `app/repositories/skipped_runs.py`
- `app/services/visibility.py`: what follows when a repository becomes public
- `docs/security.md`, `docs/privacy.md`, `docs/runbook.md`
- Migrations `0017` (old and new value in the audit log), `0018` (`sandbox_executions`) and
  `0019` (when we last heard whether a repository is private)

### How it works

```text
container 1: package list -> proxy -> PyPI        no code of the repository
container 2: code + tests + packages -> pytest    no network at all
result: kept | regression_candidate (with evidence) | discarded
```

No container ever has both the code and a way out. Each is read-only, has no rights, 512 MB
and one processor, and is removed afterwards.

### Key concepts

- **Internal network:** Docker gives it no route to the outside. This machine still had an
  address in it, and with that all its services could be reached. `isolated` removes it.
- **Egress:** traffic that goes out. Only two names are allowed, on one port.
- **gVisor:** a second kernel between the container and the real one. Production only.
- **Regression candidate:** a claim by code of a stranger. Good enough for a hint to a
  person, and for nothing that happens by itself.

### Decisions

- **The sandbox worker is a process of the host.** *Rejected:* a container with the Docker
  socket. It would be root on the machine without looking like it.
- **What the sandbox lacks is no regression.** A missing file or package discards the test.
  A real regression of that kind is missed, but a false alarm costs more trust.
- **Limits can only be lowered in the admin API.** Raising one is a change of the settings.
- **A run is used up when it starts.** After a crash it is `interrupted`, never tried again.
- **"I do not know" is a no.** If GitHub does not clearly say "private", nothing runs, and
  the run is used up. Otherwise it would stay first in line and block all others.

### Commands (PowerShell)

```powershell
docker build --tag codesage_sandbox:local sandbox-image
docker build --tag codesage_egress_proxy:local egress-proxy
$env:CODESAGE_SANDBOX_TESTS = "1"
cd backend
uv run pytest tests/test_sandbox_docker.py --no-cov     # about 4 minutes
Remove-Item Env:CODESAGE_SANDBOX_TESTS
```

### Interview Q&A

**1. How do you run code of a stranger safely?**
Split the work, so that the code never has a network. Then take away everything else: rights,
disk, memory, time. And assume that one wall fails: that is why there is gVisor as well.

**2. Why is an allowlist proxy needed if the network is internal?**
The packages have to come from somewhere. The proxy is the one door, and it opens for two
names only. It also refuses addresses, so 169.254.169.254 (cloud metadata) is out of reach.

**3. What can the sandbox not promise?**
That the result is true. The code under test runs next to pytest and could write its own
report. So nothing is ever committed because of it.

### Gotchas

- A review by a second agent found the worst one: a repository that becomes public would
  have gone on being executed, because only our own copy of "private" was asked. Now GitHub
  is asked before a run is taken and again before the code starts.
- An overrun during an emergency stop was hidden behind the older reason of the stop.
- `bytes(400_000_000)` uses no memory until something is written to it. Our test of the
  memory limit passed nothing and proved nothing until it wrote real data.

### Not verified

- gVisor, the firewall script and ARM64: these need the production machine
- Real reads from GitHub for a sandbox run

### Test results

- Full suite: 9,001 passed, 31 skipped, coverage 99.42 %. In the first run 3 tests failed: two
  lists did not know new names (corrected), and the test Redis did not answer in time on a
  busy machine (that part was repeated as a whole)
- 28 of 28 tests with real Docker (runc), by hand: they are 28 of the 31 skipped ones
- Mutations: 82 of 82 caught. One was first tried with the wrong test, and was repeated
- Development database at `0019`, no difference to the models. API and all three workers start

## 2027-01-01 - Phase 9 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| Docker SDK | start containers from Python | one file uses it, everything else is data |
| Squid | a proxy with rules by name | two names, port 443, nothing stored |
| JUnit XML | pytest's report for machines | parsed as if it came from an enemy |
| gVisor | a wall behind the wall | required in production, without a fallback |

**Architecture after this phase**

```text
review worker -> generated_tests -> sandbox worker (host) -> Docker -> sandbox_executions
administrator -> admin API -> approval, switches, limits -> audit log
```

**Security notes:** approval, consent, both switches and "still private" are asked again
before every container. A "no" stops a container that is running.

**Cost notes:** Docker and PyPI are free. One repair of a test is one paid call, within the
limits of its run.

**What I should be able to explain in an interview**

- the two containers, and why there are two
- why the host could be reached from an "internal" network
- what happens if consent is withdrawn while a test is running

## 2027-01-02 - Phase 11 (11.1 to 11.4): the dashboard

### Built

- Pages: start, sign-in, overview, repositories with the consent, reviews, one review with
  findings, generated tests and cost, own usage, and the administration
- The switch for new accounts works. It was stored and shown before, and kept nobody out

### Files

- `frontend/src/api/`: the one client, types, queries. `frontend/src/pages/`: one file a page
- `frontend/src/index.css`: every colour as a token. `src/theme/theme.test.ts` checks them
- `backend/tests/test_frontend_words.py`: compares the words of both sides
- `app/services/accounts.py`: who new may come in

### How it works

```text
page -> query (TanStack) -> api client -> /api/v1 (same address, session cookie)
change -> client adds the CSRF token -> server decides -> affected queries load again
```

The pages decide nothing. What is hidden in the browser is also refused by the server.

### Key concepts

- **Server state:** data that belongs to the server. TanStack Query loads it, keeps it and
  renews it, so no page has a copy that gets old.
- **CSRF token:** a second secret in a header. A foreign page can send our cookie, but cannot
  read this token.
- **Contrast:** 4.5:1 between text and background, computed by a test from the style sheet.

### Decisions

- **Text from a repository or the AI is always shown as text.** *Rejected:* rendering it as
  Markdown. A finding could then bring links and pictures of a stranger into our page.
- **No Shiki and no Recharts.** At most five lines of code and a few bars: plain HTML does it,
  with less to load and a stricter content policy.
- **Money stays a text with all its digits.** *Rejected:* numbers of JavaScript, which round.
- **The switch for new accounts is asked after the user was inserted.** Only the insert knows
  for certain who is new. A "no" rolls everything back.

### Commands (PowerShell)

```powershell
cd backend; uv run poe dev              # terminal 1
cd frontend; npm.cmd ci; npm.cmd run dev   # terminal 2, then http://127.0.0.1:5174
npm.cmd run lint; npm.cmd test; npm.cmd run build
```

### Interview Q&A

**1. Why is there no token in the browser's storage?**
Any script on the page could read it. The session is in an HttpOnly cookie, which scripts
cannot read.

**2. How do you keep frontend and backend from drifting apart?**
A test reads the words of both, for example each way a review can end. A new one without a
sentence for the user fails the build.

**3. What happens if an administrator opens the page of somebody without rights?**
The server answers 404, as for an address that does not exist. Hiding the menu is a courtesy.

### Gotchas

- A switch that is stored and shown, but asked by nobody, looks finished. It was found only
  when somebody wrote down what it does.
- Headless browsers have a minimum width. Phone width was looked at in frames of 390 pixels.

### Not verified

- The pages with a real review: all data in the browser check was invented

### Test results

- Backend: 9,026 passed, 31 skipped, coverage 99.42 %. Dashboard: 340 passed, build clean
- Mutations: backend 8 of 8 caught, dashboard 6 of 7. The seventh changes nothing (at the
  limit both ways give 100 %)
- The computer stopped the mutation run for lack of memory, in the middle of a mutation. The
  changed file was found by comparing with the copy, restored, and the run repeated
- Most pages looked at in Edge, wide and at phone width, with invented data. Signed out, the
  pages were also tried with the real API

## 2027-01-02 - Phase 11 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| React, TypeScript | pages from parts, with checked types | one file a page |
| Vite | fast start and build | also passes `/api` and `/auth` on, in development |
| TanStack Query | loading, errors, renewal | one file of queries |
| Tailwind, shadcn/ui | one set of tokens, accessible dialogs | only the parts we use are copied in |
| Vitest, Testing Library | tests like a user | `fetch` is a stand-in |

**Architecture after this phase**

```text
browser -> Vite (later Caddy) -> API -> services -> PostgreSQL
```

**Security notes:** same address for pages and API, so no CORS. Foreign text is never HTML.

**Cost notes:** a page never starts a paid call. "Review again" can, within the quota.

**What I should be able to explain in an interview**

- why the browser holds no token, and what CSRF is
- what happens between a click on "Withdraw consent" and the new page
- why hiding a button is not security

## 2027-01-02 - Phase 12: hardening

### Built

- 12.1 and 12.3 came with Phase 9, 12.2 with Phase 7. New here: the security review and its
  ten findings, all about the way onto a server

### Files

- `infra/after-restore.sql`, `docs/runbook.md`: a restored backup opens nothing again
- `app/llm/openai_provider.py`, `app/jobs/*_worker.py`: who has the OpenAI key

### How it works

```text
restore -> everything stopped -> after-restore.sql (one transaction, triggers on)
        -> no consent, no session, no approval, AI off, no money left for this month
```

### Key concepts

- **A backup is a time machine for rights.** It brings back every consent that was withdrawn
  since. So restoring is not only a question of data.
- **Least privilege:** each process gets the secrets it needs. The API, which the internet
  talks to, does not have the OpenAI key.

### Decisions

- **After a restore nothing can be spent before the next month.** *Rejected:* trusting the
  emergency stop alone. The books are too low after a restore, and nobody knows by how much.
- **The review was done by somebody who did not write the code.** The writer had tested all
  of it, and had tested what he had thought of.

### Commands (PowerShell)

```powershell
cd backend
uv run pytest tests/test_after_restore.py tests/test_machine_scripts.py --no-cov
```

### Interview Q&A

**1. What was the worst finding?**
The sandbox would have run without gVisor in production. The settings file said "local", and
the test of the wall named gVisor itself, so it would have been green. Now the worker says at
its start what it uses, and a real container is inspected.

**2. Why does restoring a backup revoke consent?**
It cannot be known who withdrew it since. Sending code without consent is worse than asking
again.

**3. What is still weak?**
The application is the owner of its database. Who takes over the API can switch off triggers.
It is written down as a known limit in `docs/security.md`.

### Gotchas

- In systemd a value from `EnvironmentFile` wins over `Environment=`.
- Oracle's name server has the same address as its metadata service, 169.254.169.254. Only
  port 80 may be blocked.

### Test results

See Phase 13: both are one change.

## 2027-01-02 - Phase 12 recap

**Technologies and why:** nothing new. PostgreSQL triggers, systemd and iptables are used
against our own mistakes.

**Architecture after this phase:** unchanged. Only the two workers that call the model have
the key for it.

**Security notes:** the findings and what became of them are above. Known limits are in
`docs/security.md`.

**Cost notes:** a lost or restored database cannot lead to spending twice.

**What I should be able to explain in an interview**

- why a test can be green and prove nothing
- what "fail closed" means, with the restore as the example

## 2027-01-02 - Phase 13 (13.1, 13.2, 13.4): ready to be deployed

### Built

- Images, the `prod` profile, Caddy, backups, systemd units, and the guide `docs/deploy.md`
- **Nothing is deployed.** 13.3 and 13.5 need the server, and a server needs the owner

### Files

- `frontend/Dockerfile`, `frontend/Caddyfile`: pages and API at one address, with HTTPS
- `docker-compose.yml`: migrate first, then API, two workers, egress proxy and Caddy
- `infra/`: firewall, backup, restore, and the units for systemd

### How it works

```text
internet -> Caddy (443) -> API (no open port) -> PostgreSQL, Redis (no open port)
                                 queue -> worker, review worker
host: sandbox worker -> Docker with gVisor
```

### Key concepts

- **Trusted proxy:** behind Caddy every caller seems to be Caddy. So Caddy names the caller in
  a header, and the API believes that header only from Caddy's address.
- **Content-Security-Policy:** the page may only load what comes from our own address.
- **Digest:** the exact version of a base image. A name like `3.11` can change its content.

### Decisions

- **Sign-in is opened by a switch of its own.** *Rejected:* opening it as soon as a domain is
  set. Then a half-finished server would already let people in.
- **The sandbox worker is not in Compose.** It would need the Docker socket, which is root.
- **Backups are encrypted, or are not made.** Plain text has to be asked for by name.

### Commands (PowerShell)

```powershell
docker compose --profile prod config --quiet     # prints nothing if all is well
docker build --tag codesage_caddy:try frontend
```

The commands for the server are in `docs/deploy.md`.

### Interview Q&A

**1. Why can a caller not fake their address?**
Caddy overwrites the header, and the API takes it only from Caddy.

**2. How does a new version get its database changes?**
One container runs the migrations and ends. The others start only if it ended well.

**3. What is different on ARM?**
The images have to be built for it. CI builds both for `linux/arm64`, and starts none.

### Gotchas

- Compose checks `${NAME:?}` for the whole file, also for services that are not started. Used
  for production it broke the start of the development database.
- A trial of Caddy without its address check asked the real Let's Encrypt for made-up names.

### Not verified

- gVisor, ARM64 at work (CI only builds and looks), a real domain and certificate, `iptables`
  and systemd on a server, sign-in and webhooks from the internet, the runbook as a whole

### Test results

- Full suite: 9,160 passed, 31 skipped, coverage 99.43 %. Mutations: 9 of 9 caught
- The real network of the sandbox (Docker Desktop, runc): `infra/check-egress.py` ends with 0.
  Two addresses of PyPI can be reached through the proxy, and nothing else
- 28 of 28 tests with real Docker passed again, and the sandbox worker finds all it needs
- The `prod` profile ran on a development machine: migrations, limits, headers, backup and
  restore of a backup, with throwaway data

## 2027-01-02 - Phase 13 recap

**Technologies and why**

| Technology | Why | How it works here |
|---|---|---|
| Caddy | HTTPS without work | gets certificates itself, serves pages, passes on the API |
| Compose profiles | one file for both worlds | `prod` only adds services |
| systemd | starts things after a reboot | sandbox worker, firewall, backup |
| gpg | backups nobody else can read | the dump goes through a pipe, never onto the disk |

**Architecture after this phase:** see "How it works".

**Security notes:** closed after the installation: sign-in, AI and sandbox. Each is opened by
the owner in a step of its own.

**Cost notes:** planned for free services only. Nothing was ordered.

**What I should be able to explain in an interview**

- the way of a request from the internet to the database
- why there are three switches, and who may use them
- what happens on this server after a power cut

## 2027-01-02 - Phase 14 (14.1): the documents

### Built

- A README that can be read in three minutes. All details moved to `docs/development.md`
- Open: the demo video (14.2), which needs a running demo and the owner

### Files

- `README.md`, `docs/development.md`, `docs/images/review.png`

### How it works

Each document has one reader: the README somebody who decides whether to look closer,
`development.md` somebody who works on it, `deploy.md` and `runbook.md` the owner,
`security.md` and `privacy.md` somebody who has doubts.

### Key concepts

- **A claim needs a proof.** Numbers come from `evals/results/`. What was tested with
  simulated answers says so.

### Decisions

- **The picture shows invented data, and says so.** *Rejected:* no picture until there is a
  real review. A reader would not see what the project is.

### Commands (PowerShell)

```powershell
code README.md     # then Ctrl+Shift+V for the preview
```

### Interview Q&A (the whole project)

**1. What was the hardest part?**
Money. A limit that is asked before a call and written down after it does not hold if two
calls run at once. So the highest price is set aside first, in one transaction.

**2. What would you do differently?**
Write down what each switch does on the day it is made. The one for new accounts was made in Phase 4 and did
nothing until Phase 11.

**3. What is missing for real users?**
Measurements with the model, a database role with fewer rights, deletion of accounts, and a
second server.

### Gotchas

- Moving a text breaks what reads it: one test looked into the README for the admin routes.

### Test results

- No code of the application was changed. The tests that read the documents pass, and the
  full suite runs in CI. Every link between the documents leads somewhere

## 2027-01-02 - Phase 14 recap, and where the project stands

**Technologies and why:** Markdown, and Mermaid for the picture of the architecture, because
GitHub shows both without a tool.

**Architecture after this phase:** the picture is in the README.

**Security notes:** the known limits are public, in `docs/security.md`.

**Cost notes:** no paid call to OpenAI was ever made.

**What only the owner can do**

1. GitHub App: permissions "Contents: Read-only", "Pull requests: Read and write",
   "Checks: Read and write", and the event "Repository"
2. OpenAI: credit, auto-recharge off, the key, the price, and both switches. Then the
   evaluation with the model
3. The server and the domain: `docs/deploy.md`
4. The video, and private vulnerability reporting in the settings of the repository

**Decisions that are open**

- A pull request with the kept tests: needs write access to the code of users
- Deleting an account with all its data: there is no way yet
- Everybody who can read a repository sees its findings and what its reviews cost

**What I should be able to explain in an interview**

- the way of a pull request through the whole system, and where it can stop
- what happens to a repository's code, from the consent to the deletion
- three things that were wrong, how they were found, and what changed

## 2027-01-02 - After Phase 14: a test that failed once

Built: nothing new. CI on `main` failed once after PR 14, which had been green itself.

- **Why:** the test of the time limit shared one database connection for everything. On a slow
  machine the limit hit in the middle of a query and ended that connection, and the next step
  of the test needed it.
- **Is it a mistake of CodeSage?** No, and that is tested now: with a query that hangs, the run
  is stored as `interrupted`. Each step there has a connection of its own.
- **Files:** `tests/test_sandbox_runs.py`, `tests/test_run_processing.py` (had the same weakness)
- **Decision:** the cause was looked for. *Rejected:* pressing "run again". It would have been
  green, and would have failed again on another day.
- **Interview:** a test that fails sometimes is either a bad test or a real race. Only the
  reason tells which.
