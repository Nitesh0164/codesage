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
