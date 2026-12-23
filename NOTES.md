# CodeSage — build notes

Append-only learning log. One entry per step (template in CLAUDE.md), one
recap per phase. Newest entries at the bottom.

## Progress

- [x] Phase 0.1 — Pre-flight + monorepo skeleton (2026-12-23)
  - [x] Pre-flight checks recorded
  - [x] Skeleton plan approved
  - [x] Skeleton built, lint + tests green
  - [x] Manually verified
- [ ] Phase 0.2 — docker-compose.yml (project `codesage`)
- [ ] Phase 0.3 — Core: settings, logging, error handlers, /health, /ready
- [ ] Phase 0.4 — pre-commit, pytest + coverage, test DB fixture, CI skeleton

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
