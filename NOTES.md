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
