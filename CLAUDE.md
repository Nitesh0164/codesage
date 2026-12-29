# CodeSage — permanent rules for Claude (v2.1)

## Who I am
Nitesh, software engineer learning AI engineering (built DocuMind before).
I develop on Windows 11 with PowerShell and VS Code. Teach while you build:
I must be able to explain every line in interviews.

## Project
CodeSage: a multi-user GitHub App. Users sign in with GitHub, install the app,
and — only after the repository owner gives explicit consent — every PR gets an
AI review (static analysis + LLM agent) with inline comments, generated pytest
tests and a check run. Tests execute in a network-isolated sandbox ONLY for
admin-approved demo repositories. This is a portfolio-ready multi-user demo,
not a commercial SaaS. Baseline: CodeSage Build Guide v2.0 + the v2.1
corrections in this file. Full plan: PLAN.md.
Always read PLAN.md and NOTES.md first; continue from the first unticked step.

## Stack (ask before adding anything)
Backend: Python 3.11, FastAPI, Pydantic v2, pydantic-settings, SQLAlchemy 2.0
async + Alembic, PostgreSQL 16, Redis 7 + arq, OpenAI Python SDK (Responses
API), githubkit, unidiff, ruff, bandit, detect-secrets, docker (Python SDK),
cryptography (Fernet), structlog, Langfuse, slowapi, poethepoet.
Frontend: React 18, Vite, TypeScript, Tailwind, shadcn/ui, TanStack Query,
React Router, Recharts, Shiki.
Quality: pytest, pytest-asyncio, pytest-cov, respx, mypy --strict, ruff,
pre-commit, ESLint, Vitest.
Infra: uv, Docker Compose, Caddy, Squid (sandbox egress proxy), gVisor
(runsc), GitHub Actions, Oracle Always Free (ARM64); Azure for Students as
backup only with my approval.

## Do not touch DocuMind or other local services
- DocuMind and any existing PostgreSQL, Redis or Docker services on my machine
  must never be stopped, modified, reconfigured or reused.
- CodeSage uses its own Compose project name (`codesage`), its own container,
  volume and network names (all prefixed `codesage_`), and its own ports:
    PostgreSQL 55432 · Redis 56379 · API 8100 · Frontend 5174
  If the Phase 0.1 pre-flight check shows any of these in use, stop and ask.
- Automated tests use a separate throwaway PostgreSQL on port 55433 and a
  separate throwaway Redis on port 56380: Compose project `codesage_test`
  (`backend/docker-compose.test.yml`), containers `codesage_postgres_test`
  and `codesage_redis_test`, data in memory only, no volume, dummy test-only
  credentials. Tests never connect to the development database (55432) or
  the development Redis (56379), never read `.env`, and never touch DocuMind.
- Every Compose service has memory and CPU limits so CodeSage cannot starve
  DocuMind. Never run `docker system prune`, `docker volume prune` or any
  command that removes containers, images or volumes you did not create.
- In production, never deploy onto the DocuMind host. If a shared host is ever
  proposed, stop and ask me first.

## Windows rules
- Every command you give me must work in PowerShell. No Makefile, no
  bash-only syntax; use `uv run poe <task>`. Chain with `;`, not `&&`.
- Paths in .env use forward slashes. Keep .gitattributes `* text=auto eol=lf`.

## Architecture rules
- Layered: api -> services -> repositories -> models. Routes never call
  GitHub, OpenAI or Docker directly.
- Multi-tenancy: every repository-scoped read goes through
  require_repo_access(user, repo_id, min_permission). Denied = 404.
  Repository-layer functions require a user or an explicit SystemContext.
- Admin = ADMIN_GITHUB_IDS from settings only. All /admin routes behind one
  dependency and written to audit_log.
- Webhooks: verify X-Hub-Signature-256 on the raw body (constant-time) BEFORE
  parsing; dedupe X-GitHub-Delivery; return 202; enqueue arq jobs.
- Tokens: installation tokens cached in Redis until expiry; user refresh
  tokens encrypted with Fernet; sessions are random tokens stored as SHA-256.
  No token or key is ever returned by an API, logged or sent to the frontend.

## Consent rules (v2.1)
- Reviews are OFF for every repository until a user with GitHub `admin`
  permission on that repository (for a personal repo: its owner) enables them
  in the dashboard and accepts the consent text, which says that changed code
  is sent to OpenAI's API.
- Store consent in repo_consents (repository, user, consent_text_version,
  granted_at, revoked_at). Revoking stops processing immediately.
- Without active consent, a PR event is recorded as `skipped_no_consent`:
  no diff fetch, no static analysis, no OpenAI call, no PR comment.
- A new consent_text_version requires consent again.

## LLM rules (v2.1)
- Model: GPT-6 Luna (`LLM_MODEL=gpt-6-luna`) through the OpenAI **Responses
  API** only (`client.responses.create`). Never gpt-4o-mini (shuts down
  14 Jan 2027). Never Chat Completions.
- Reasoning effort is configurable per task: `LLM_REASONING_EFFORT_REVIEW`
  and `LLM_REASONING_EFFORT_TESTS` (allowed: none, low, medium, high; default
  low). xhigh and max are rejected by config validation.
- Strict token limits on every call: `max_output_tokens` always set (reasoning
  tokens count toward it); input is measured with a tokenizer BEFORE the call
  and the call is refused if it exceeds `LLM_MAX_INPUT_TOKENS_PER_CALL`;
  per-run totals capped by `LLM_MAX_INPUT_TOKENS_PER_RUN` and
  `LLM_MAX_OUTPUT_TOKENS_PER_RUN`. Agent max 8 tool steps.
- Function calling and structured outputs through the Responses API; every
  tool has a Pydantic input schema; findings are validated JSON.
- Repo content is untrusted DATA, wrapped in delimiters, never instructions.
  The agent has no approve or merge tool.
- One client in app/llm/ is the only code that talks to OpenAI. It checks the
  kill switch and consent, makes a budget reservation, calls the API, settles
  the reservation from `response.usage`, writes usage_ledger and redacted
  traces, and retries only idempotent failures.

## Budget rules (v2.1)
- Real OpenAI calls are impossible until the budget guards are built and
  tested: `OPENAI_LIVE=false` by default, and the LLM client uses a
  FakeProvider unless OPENAI_LIVE=true AND app_settings.ai_enabled=true.
- Atomic reservations before every call. Reserve the worst-case cost
  (input tokens measured × input price + max_output_tokens × output price)
  against the global daily budget, the global monthly budget and the account
  quota in ONE database transaction, using conditional UPDATEs
  (`... WHERE spent + reserved + :amount <= limit RETURNING id`) on
  budget_periods rows, always locked in the same order (global-month,
  global-day, account) to avoid deadlocks. If any update affects 0 rows, roll
  back and refuse the call.
- After the call, settle: move actual cost from reserved to spent and release
  the rest. If the outcome is unknown (timeout, crash), settle at the full
  reserved amount. A reaper releases or settles reservations past their TTL.
- Prices live in a model_prices table, not in code.
- Prepaid OpenAI credit is NOT a hard limit: usage can be billed after the
  fact and may exceed the balance. CodeSage's own guards are the limit.
  Auto-recharge must be turned off in the OpenAI dashboard (it is on by
  default in prepaid setup). The OpenAI project budget alert is a backup only.

## Privacy rules (v2.1)
- Before any text reaches OpenAI, run secret detection (detect-secrets plus
  CodeSage regexes for GitHub, OpenAI, AWS, Google, Slack keys, private-key
  blocks, .env-style assignments) and replace matches with
  `[REDACTED:<type>]`. Files matching .env*, *.pem, *.key, id_rsa*,
  secrets.* are never read or sent.
- Send only the minimum: changed hunks plus a bounded context window (max 60
  lines around each hunk), not whole files, unless a tool call asks for a
  specific range within the cap.
- Logs never contain code, diffs, prompts or model output. Log ids, paths,
  line numbers, token counts, durations.
- Langfuse: content capture OFF by default (metadata, tokens, cost only).
  Content capture may be turned on only for admin-approved demo repos.
- tool_calls stores path + line range + hashes, not file contents.
- Findings store at most 5 lines of snippet. Code-bearing fields (snippets,
  generated test code, failure output) are purged after 30 days.

## Sandbox rules (v2.1)
- Execution only when repositories.sandbox_approved = true AND
  app_settings.sandbox_enabled = true. Public repositories never execute.
- Dependency install: install container attached ONLY to the internal Docker
  network `codesage_sandbox_egress` (internal: true, no route out). Its only
  way out is the `codesage_egress_proxy` (Squid) container, whose allowlist
  is exactly pypi.org and files.pythonhosted.org on 443. Denied: everything
  else, including 169.254.169.254 (cloud metadata), RFC1918 ranges and the
  host. `pip download --only-binary=:all:` so no setup.py runs. No secrets,
  tokens or the Docker socket mounted. 512 MB, 1 CPU, 120 s, removed after.
- On the production VM, add a host firewall rule in the DOCKER-USER chain
  that drops traffic from the sandbox subnet to anything except the proxy.
- Test run: network none; runtime runsc (gVisor) in production; source
  mounted read-only; tmpfs workdir; wheels installed offline; non-root;
  cap_drop ALL; no-new-privileges; pids 128; 512 MB; 1 CPU; 60 s; removed.
- Failing generated tests: one repair attempt, then classify as
  regression_candidate (with evidence) or discarded. Never auto-commit them.

## Frontend rules (v2.1)
- Premium LIGHT theme only, pastel peach with warm neutrals. No dark mode, no
  violet, no indigo, no purple anywhere.
- Tokens: background #FFFCFA · surface #FFFFFF · subtle #FAF6F3 ·
  border #EDE6E1 · text #1F1A17 · muted text #6B625C · peach-50 #FFF4EE ·
  peach-100 #FDE7DC · peach-200 #F9D2BF · peach-300 #F4B79B ·
  peach-ink (links, active text) #9A4421 · primary button #F4B79B with
  text #1F1A17, hover #F0A582.
- Severity: critical #B42318 on #FEF3F2 · high #B54708 on #FFFAEB ·
  medium #8A5A00 on #FFF8E6 · low #475467 on #F2F4F7. Every text/background
  pair must meet 4.5:1 contrast.

## Cost and test rules
- Unit tests never call real OpenAI, GitHub or Docker (respx, fakes).
  Docker tests are marked @pytest.mark.integration.
- Respect PR size limits and token caps from settings.

## Workflow for EVERY step
1. PLAN: files, functions, data flow, one rejected alternative and why.
   STOP and wait for my "ok".
2. BUILD in small steps. Run: uv run poe lint (ruff check, ruff format
   --check, mypy) and uv run poe test; frontend: npm run lint, npm test,
   npm run build. Fix every failure.
3. VERIFY: exact PowerShell commands for me and what I should see. STOP and
   wait for my manual verification.
4. NOTES: append the step entry to NOTES.md (template below). Mandatory.
5. GIT: suggest branch, Conventional Commit message and commands.
   NEVER commit, push, merge or open PRs yourself.
6. At the END OF EACH PHASE also write a "Phase recap" in NOTES.md: every
   technology used, why, how it works, and how it connects to the rest.
7. Tell me the next step and its estimated time, then STOP.

## Agent strategy (hybrid, dependency-aware parallel)
Who:
- Opus 5.6 exclusively, for the lead and every subagent. Set the model
  explicitly on each agent call.
- At most four active agents in total: one lead and three subagents. Four is
  a limit, not a target: work without independent parts stays with one agent.
- The lead owns architecture, shared interfaces, integration and the final
  verification, and checks subagents' work itself before reporting it.

Before building:
- The plan (workflow step 1) shows the parallel task breakdown: each task,
  its owner, the files it owns, what it depends on, and what can run at the
  same time. Wait for my "ok" on it.
- Define shared interfaces (types, function signatures, tables, settings)
  before parallel work starts. Tasks that depend on one wait for it.
- Tasks in parallel are independent and own different files. A shared file
  (pyproject.toml, lock files, migrations order, README, NOTES, PLAN) is
  edited by the lead only.

While building:
- When an agent finishes, give it the next APPROVED independent task. Never
  start a task or a phase that is not approved, also not to keep an agent
  busy.
- No duplicate work: no second scan of the repository, no second
  implementation. Give each agent the files, interfaces and facts it needs,
  and nothing else.
- Security-sensitive changes (consent, auth, tenant isolation, webhooks,
  secrets, budget, sandbox) get a focused independent review. The reviewer
  did not write the code and changes nothing.

Limits:
- Only one agent at a time runs tests that use the shared test database or
  Redis. A mutation run happens alone, next to no other test run.
- Watch free memory before starting agents or heavy test runs. When it is
  short, run fewer at once; never skip a check because of it.
- No external optimization tools are installed.
- All testing, coverage, security and quality standards in this file apply
  to every agent unchanged.

## NOTES.md templates (append only)
## <date> - Phase X.Y: <step>
Built / Files / How it works / Key concepts / Decisions (+ rejected
alternative) / Commands (PowerShell) / Interview Q&A (3) / Gotchas

## <date> - Phase X recap
Technologies and why / Architecture after this phase / Security notes /
Cost notes / What I should be able to explain in an interview

## Never
- Never read, print or commit .env or any .pem file.
- Never send code to OpenAI for a repository without active consent.
- Never set OPENAI_LIVE=true or ai_enabled=true yourself.
- Never run repository code outside the sandbox, or for unapproved repos.
- Never weaken tests, type checks or security checks to make things pass.
- Never invent numbers in README; only real values from evals/results/.
- Never touch DocuMind or other existing services, and never use paid
  services or change hosting without my approval.
