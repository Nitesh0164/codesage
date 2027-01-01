# CodeSage — build plan v2.1

Baseline: CodeSage Build Guide v2.0 (approved). v2.1 adds: Responses API with
configurable reasoning effort and strict token limits, atomic budget
reservations built before any real OpenAI call, explicit repository-owner
consent, secret redaction and data minimisation, enforced egress restrictions
for dependency installs, a pastel-peach light theme, and isolation from
DocuMind and other local services. Everything else in v2.0 is unchanged.

Each phase = one branch + one PR.

Autonomous mode since 2027-01-01 (decided by the repository owner): Claude
goes on from step to step without waiting, verifies each one itself, and
commits, pushes, opens the PR and squash-merges a phase once all CI checks are
green. Never: force-push, bypassing CI, deleting branches, paid API calls, live
AI, real secrets, DocuMind, public deployment, destructive database changes.
Those still need the owner.

Checkpoint: Phases 5 to 12, the files of 13 and the documents of 14 are built, tested with simulated answers only. Open and the
owner's: 4.6 (billing, price, both switches) and the real test transfer of 5.1
(webhook delivery, App permissions "Contents: Read-only" and "Pull requests: Read
and write" and "Checks: Read and write"). Next: the steps of the
owner, at the end of NOTES.md.

## Phase 0 — Scaffold (feat/scaffold)
0.1 Pre-flight + monorepo skeleton
    - Record existing Docker containers, Compose projects, volumes, networks,
      listening ports and local PostgreSQL/Redis services in NOTES.md.
      Confirm ports 55432, 56379, 8100, 5174 are free; otherwise stop.
    - Create backend/ (src layout, pyproject.toml, uv, poe tasks), frontend/
      (Vite React TS, empty app), sandbox-image/, egress-proxy/, evals/,
      docs/, .gitattributes, .gitignore, .env.example, README stub.
0.2 docker-compose.yml with project name `codesage`: codesage_postgres
    (55432), codesage_redis (56379), named volumes and networks prefixed
    codesage_, memory/CPU limits on every service; prod profile for api,
    worker, sandbox-worker, egress-proxy, caddy. All images multi-arch.
0.3 Core: settings (validated, incl. LLM and budget settings), structlog +
    request_id, error handlers, /health, /ready.
0.4 pre-commit, pytest + coverage, test DB fixture, CI skeleton
    (backend, frontend, arm64 buildx check).

## Phase 1 — GitHub App + webhooks (feat/github-app)
1.1 App JWT -> installation token (Redis cache).
1.2 POST /webhooks/github: HMAC, delivery dedupe, 202, enqueue.
1.3 Models + first migration (Alembic): installations, repositories.
    installation, installation_repositories, github_app_authorization
    handlers: upsert installations and repositories; uninstall and removal
    mark rows, they are not deleted. Moved here from 1.4 (2026-12-23):
    the handlers need the tables they write to.
1.4 Model + migration: webhook_deliveries. Durable delivery tracking in
    PostgreSQL (dedupe and time of first arrival move out of Redis).

## Phase 2 — Users, auth and tenant isolation (feat/auth)
2.1 GitHub web flow: /auth/github/login + callback, state in Redis.
2.2 users, user_credentials (Fernet), sessions (hashed), /me, /auth/logout,
    CSRF token for state-changing requests.
2.3 Access sync -> repo_access (login, after install, every 15 min,
    revocation events).
2.4 require_repo_access, scoped repository layer, admin dependency.
2.5 Isolation test suite (2 users × 2 installations, every endpoint).

## Phase 3 — Consent and repository enablement (feat/consent)
3.1 repo_consents table; consent_text_version in settings; consent text
    explains that changed code is sent to OpenAI's API.
3.2 POST /repos/{id}/consent and DELETE /repos/{id}/consent: only users with
    GitHub admin permission on the repo (verified live with the user token).
3.3 reviews_enabled requires active consent; revocation disables at once.
3.4 PR events for repos without consent -> run status skipped_no_consent,
    no GitHub or OpenAI calls. Tests for all paths.

## Mandatory safeguards (added 2026-12-28, after Phase 3)
Gaps found in Phase 3. Each one has a deadline. A phase that names a
safeguard as its gate does not start before that safeguard is built, tested
and manually verified. How each is built is approved in its own step.

S1 Consent version rollback protection. Deadline: before 5.1.
   Setting CONSENT_TEXT_VERSION back to an earlier version must never make
   an older consent count again, also where nobody accepted the version in
   between. It must hold while processes run with different settings.
S2 Repository transfer and out-of-order events. Deadline: before 5.1.
   A consent given before a repository left an installation must not count
   after its return, in whatever order GitHub's deliveries arrive,
   including transfer away and back with the other installation's "added"
   arriving last. Events that are late, repeated or missing must fail
   closed.
S3 Switching reviews on authorizes nothing from before. Deadline: before
   5.1. An event is eligible only if consent AND the reviews switch were
   both on when it was received and still are when it is processed.
   Switching on, or off and on again, never makes an earlier event
   eligible, also not through a retry or a redelivery.
S4 No remaining consent gap before actual review processing. Deadline:
   before 5.1 for the event times, 5.1 to 7.2 for the gate.
   - A consent or a switch counts for an event only if it was committed
     when the event was received; at a tie or in doubt the answer is no.
   - The gate is asked again, with the event's own arrival time, right
     before every GitHub fetch, every OpenAI call and every publication.
     "Allowed" is never stored or passed on as a fact.
S5 Sandbox approval is revoked like consent. Deadline: before Phase 9.
   Everything that ends a repository's consent through GitHub (removal,
   transfer, suspension, uninstall), also when the event arrives late,
   clears sandbox_approved. It never comes back by itself.
S6 Skipped review runs are deleted after 90 days. Built in 12.3.

Status: S1, S2, S3, the event-time part of S4, and S5 are built and
manually verified (migration 0010, 2026-12-29). Open: the gate before every outside
call (S4, 5.1 to 7.2), the test transfer (S2, first thing in 5.1), S6.

Tests for each: the order of events in every permutation that matters,
races with real commits, retries and redeliveries, and a deliberate
breakage of the safeguard that a test must catch.

## Phase 4 — Budget guards and quotas, before any real AI call (feat/budget)
4.1 Tables: model_prices (append-only, entered by a person), budget_periods
    (scope global day/month, account month; UTC; limit_usd, spent_usd,
    reserved_usd), budget_reservations (exact price row, amount, status
    reserved | dispatched | released | settled | settled_unknown,
    expires_at), account_quotas (reviews per day/month per GitHub account),
    app_settings (ai_enabled, sandbox_enabled, signups_enabled,
    ai_emergency_stop). Done and verified 2026-12-29 (migration 0011).
4.2 Reservation service: worst-case estimate; one transaction with ordered
    conditional UPDATEs on global-month, global-day and account rows;
    settle from actual usage; unknown outcome settles at full reservation;
    reaper for expired reservations. From the 4.1 review: relative UPDATEs in
    SQL; the day, and the time for the price, come from the database clock;
    the account comes from the repository, never from a caller; the settings
    row is locked last; a dispatch is its own short transaction without
    network I/O, with an idle-in-transaction timeout, and a failed commit of
    it means "not sent"; the reaper waits for the call timeout, closes one
    row per transaction and goes on past one it cannot close. Decided 2026-12-29: unused
    reservations and definitely uncharged requests are released; an HTTP
    failure is never proof of "no charge" (OpenAI documents none for 4xx,
    5xx, timeouts or lost connections); uncertain charges and crashes count
    in full; successful calls are settled from actual usage. More used than
    reserved, in tokens or money: real cost recorded, emergency stop on.
    Done and verified 2027-01-01 (migration 0012).
4.3 LLM client skeleton with FakeProvider; OPENAI_LIVE=false default;
    kill switch, emergency stop and consent checks; token measurement and
    caps; usage_ledger. The stop is read again right before sending; the
    SDK makes no retries of its own (one reservation per attempt). What the
    price row assumes has to be fixed in the request: standard service tier,
    no 12-hour cache writes (they cost twice the default ones), no regional
    processing surcharge, input below the long-context threshold. No
    redirects either: the proof "never connected" holds for the first attempt
    only. The limit for one call is shorter than DISPATCHED_GRACE. A repeated
    call (6.1, "retries") always needs a reservation of its own. Only the HTTP
    call stands in the `try` whose error may become that proof. Input is
    measured with a margin: more tokens than reserved switch AI off.
    The client's gate gets the UnsavedAnswers of the worker's settler
    (ctx[UNSAVED_ANSWERS]), never one of its own. The proof is tested with
    the real SDK client.
    Lifting a stop (admin page, 11) lifts the one that was shown, not a
    newer one.
    Done and verified 2027-01-01 (simulated answers only; migration 0013).
4.4 Concurrency test: 50 parallel reservations against a budget that fits
    10 -> exactly 10 succeed, spent + reserved never exceeds the limit.
    Done and verified 2027-01-01 (day, month and account; five workers).
4.5 quota_blocked runs with a polite PR comment; rate limits with `limits.aio`
    (slowapi, planned first, counts with blocking calls to Redis). The input of
    a call is measured as one token per UTF-8 byte: an upper bound for every
    vocabulary, needs no download.
    Done and verified 2027-01-01.
4.6 Gate: only after 4.4 passes do I set up OpenAI billing (auto-recharge
    OFF, $5 minimum top-up, project budget alert) and flip OPENAI_LIVE.

## Phase 5 — Diff ingestion (feat/diff-ingestion)
Gate: S1, S2, S3 and the event-time part of S4 are done and verified.
5.1 First: a real test transfer, away and back, to see which events GitHub
    sends (undocumented; S2 depends on at least one of them arriving).
    Then pull_request events (consented repos only) -> pull_requests +
    review_runs(queued). The run keeps the event's arrival time and its
    authorization snapshot; the gate is asked again, with both, before
    every outside call (S4).
    Queued runs older than an hour are not started (they wait since 4.5).
    Built 2027-01-01 (migration 0014). Reviews have a worker and a queue of their
    own (app.jobs.review_worker): the prod profile needs a service for it (Phase 13).
    The real transfer was NOT done: it needs the owner.
5.2 Fetch files + diff, parse with unidiff, valid comment lines.
    Done 2027-01-01 (simulated answers only).
5.3 Filters: Python only; skip vendor/migrations/generated; never read
    .env*, *.pem, *.key, secrets.*; PR size limits.
    Done and verified 2027-01-01.
5.4 Secret detection + redaction and context minimisation (hunks + max 60
    lines context). Tests with planted fake keys.
    Done and verified 2027-01-01.

## Phase 6 — Review agent (feat/review-agent)
6.1 Tool definitions and the output schema count as input tokens: they have to
    be part of LlmRequest and of the measured bound. The proof "never connected"
    is tested with the real SDK client.
    OpenAIProvider on the Responses API: gpt-6-luna, reasoning.effort from
    settings (none|low|medium|high), max_output_tokens always set, function
    tools, structured output schema, retries for idempotent failures.
    Built 2027-01-01, never called. No retries: a failed call may have cost money.
6.2 Tools: get_diff, read_file (bounded range), search_repo, run_linter
    (ruff JSON), run_security_scan (bandit JSON).
    Done 2027-01-01.
6.3 Agent loop (max 8 steps) -> validated findings; merge with ruff and
    bandit, dedupe, confidence >= 0.6, max 15 comments.
    Done 2027-01-01 (migration 0015, simulated answers only). With it the 30-day
    deletion of 12.3, which has to exist before a real call.
6.4 Redacted traces: Langfuse metadata only by default; tool_calls store
    path + range + hash. Log audit test: no code in logs.
    Done 2027-01-01. Langfuse itself was not tried (needs the owner's keys).
6.5 Prompt-injection suite (10 cases).
    Done 2027-01-01.

## Phase 7 — Publishing (feat/inline-comments)
7.1 One review with inline comments + suggestion blocks.
    Done 2027-01-01 (simulated answers only).
7.2 Summary comment + check run; fingerprints to avoid repeats.
    Done 2027-01-01 (simulated answers only). Brought forward with it: 12.2, and the
    API to read runs for 11.3.

## Phase 8 — Test generation (feat/test-generation)
8.1 generate_tests per changed public function in the repo's style.
    Done 2027-01-01 (simulated answers only; off by default).
8.2 Validator (ast + banned calls/imports). Unapproved repos: stored as
    generated, not executed.
    Done 2027-01-01.

## Phase 9 — Sandbox (feat/sandbox)
Gate: S5 is done and verified before 9.1.
Done 2027-01-01 with runc: 9.1 to 9.4, 9.6 and 9.5 without the follow-up PR.
Open: that PR (needs write access to the code of users: the owner decides), gVisor and
ARM64 (production machine). Brought forward: server side of 11.3 and 11.4, 12.1, S6.
9.1 sandbox-image (ARM64 + x86); sandbox worker on its own queue.
9.2 Egress proxy: Squid container with allowlist pypi.org and
    files.pythonhosted.org:443 only; internal network
    codesage_sandbox_egress; deny metadata, private ranges and host.
9.3 Install container on the internal network only, via proxy,
    `pip download --only-binary=:all:`; no secrets; limits.
9.4 Test container: network none, limits, runsc in production; JUnit parse;
    sandbox_executions.
9.5 Repair once; classify kept / regression_candidate / discarded;
    follow-up PR with kept tests for approved repos.
9.6 Escape and egress suite: direct internet blocked, non-allowlisted host
    via proxy blocked, 169.254.169.254 blocked, host blocked, fork bomb,
    infinite loop, write outside tmp; pip download from PyPI works.

## Phase 10 — Evals (feat/evals)
10.1 15 seeded-bug PRs on codesage-playground + evals/cases.json.
     Done 2027-01-01 as 22 local cases (15 seeded, 5 clean, 2 with an injection).
10.2 run_evals.py: precision, recall, line accuracy, FP per PR, test pass
     rate, regression-candidate precision, latency p50/p95, cost per PR,
     reasoning effort none vs low comparison.
10.3 Baseline + one experiment (with vs without static analysis context).
     Baseline without AI measured 2027-01-01. The runs with the model (10.2, 10.3)
     are built but open: they cost money and need the owner.

## Phase 11 — Dashboard (feat/dashboard)
Done 2027-01-02, looked at in a browser with invented data.
11.1 Pastel-peach light design system (tokens from CLAUDE.md) in Tailwind
     config + shadcn theme. No dark mode, no violet or indigo.
11.2 Landing, login, overview, repositories (with consent flow),
     repository detail.
11.3 Run detail: timeline, findings, generated tests, agent trace, usage.
11.4 My usage. Admin: spend vs budgets with live reservations, quotas,
     kill switches, model + reasoning effort, sandbox approvals, users,
     audit log.

## Phase 12 — Hardening (feat/hardening)
Done 2027-01-02, with a security review. Its findings are in NOTES.md.
12.1 Job retries, timeouts, stuck-run reaper, re-run button. How to repair
     budget books that are out of balance (only possible by hand, with the
     triggers off; the clean-up reports such rows as failed every minute).
12.2 GitHub 403/429 backoff; secondary rate limits. A size limit for JSON
    request bodies: FastAPI reads them before the rate limit is asked.
12.3 30-day purge of code-bearing fields; skipped review_runs
     (skipped_no_consent, skipped_reviews_off) deleted 90 days after they
     were created (S6); security review; coverage >= 80%.

## Phase 13 — Deploy (feat/ship)
Done 2027-01-02: 13.1, 13.2 and the code of 13.4. Open, and the owner's: 13.3, 13.5,
the public App. The steps are in docs/deploy.md.
13.1 Production Dockerfiles (multi-stage, non-root), compose prod profile.
13.2 GitHub Actions: backend, frontend, arm64 buildx check.
13.3 Oracle A1 VM (never the DocuMind host): Docker, gVisor, OS firewall
     + VCN rules, DOCKER-USER egress rule for the sandbox subnet,
     DuckDNS, Caddy, nightly backups. PostgreSQL keeps synchronous_commit
     on: "dispatched is on record before the request leaves" depends on it.
13.4 Before sign-in is allowed in public: Caddy named as the only trusted proxy
    (uvicorn proxy_headers, `client_address`), otherwise everybody is counted
    as one caller. Production GitHub App public; webhooks + callback on the domain.
13.5 Verification gate: escape + egress suite under runsc on the VM, then
     enable the sandbox for approved demo repos only.

## Phase 14 — Docs + demo (docs/readme)
Done 2027-01-02: 14.1. Open: 14.2, the owner's.
14.1 README (pitch, GIF, architecture, eval tables, security, privacy and
     consent, demo vs SaaS, limits), docs/security.md, docs/privacy.md,
     docs/runbook.md.
14.2 2-minute demo video; resume links updated.

## Timeline
Day 1: Phases 0–1 · Day 2: Phases 2–3 · Day 3: Phases 4–5 ·
Day 4: Phases 6–7 · Day 5: Phases 8–9 · Day 6: Phases 10–11 ·
Day 7: Phases 12–14. About 7 days of 10–12 hours.
