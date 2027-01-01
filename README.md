# CodeSage

A GitHub App that reviews pull requests in Python. It runs static analysis, lets an AI agent
look at the change, and writes what it finds next to the code. It can also write pytest tests
and run them in a sandbox.

I built it to learn how to put an AI feature into production **safely**: with consent, hard
money limits, and no trust in what a repository or a model says.

> **Status:** everything below is built and tested, but with simulated answers of OpenAI and
> GitHub. The model has not reviewed a real pull request yet, and nothing is deployed.

![A review in the dashboard, with invented data](docs/images/review.png)

*The page of one review. The data in this picture is invented.*

## What makes it interesting

- **Consent first.** Reviews are off until an administrator of the repository has read what
  is sent to OpenAI and agreed. Withdrawing stops a review that is running.
- **Money limits that hold.** The highest possible price of a call is set aside in one
  database transaction before the call, for the day, the month and the account. Fifty calls
  at once cannot spend more than what is left.
- **The model has no power.** It can read parts of the repository and report findings. It
  cannot approve, merge or commit. Text in a repository is data for it, never an order.
- **Secrets are removed** before anything leaves the server, and only parts of files are
  sent. Such a search can miss something, and the consent text says so.
- **Two containers for generated tests.** One gets the packages and never sees the code. The
  other has the code and no network. Code of a public repository is never run.
- **Nobody sees the data of others.** Each access asks the rights the user has at GitHub, and
  a denied one looks like an address that does not exist.

## How it works

```mermaid
flowchart LR
  GH[GitHub] -- signed webhook --> API
  B[Browser] --> API[API<br/>FastAPI]
  API --> PG[(PostgreSQL)]
  API --> Q[(Redis queue)]
  Q --> RW[Review worker]
  RW -- consent? budget? --> PG
  RW -- redacted parts of code --> AI[OpenAI]
  RW -- comments, check run --> GH
  RW --> SW[Sandbox worker]
  SW --> C1[packages<br/>proxy to PyPI, no code]
  SW --> C2[tests<br/>code, no network]
```

1. GitHub reports a pull request. The signature is checked before anything is read.
2. Without consent it is written down as skipped. Nothing is fetched and nothing is sent.
3. Ruff and bandit look at the changed lines. Then the agent does, in at most eight steps.
4. Findings are checked against the lines that were really changed, and posted as comments.
5. For changed functions the model can write tests. They are suggestions and never committed.

## Measured quality

22 small cases in `evals/`, 17 known mistakes. Measured are ruff and bandit **without** the
AI: the line that a review by the model has to beat.

| Run | Model (effort) | Static context | Precision | Recall | Right line | False positives per PR (clean PRs) | Seconds p50 / p95 | Cost per PR | Measured |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| static-analysis-only | none | - | 86% (6/7, 95% CI 49% to 97%) | 35% (6/17, 95% CI 17% to 59%) | 100% (6/6, 95% CI 61% to 100%) | 0.05 (0.20) | 0.7 / 0.8 | $0 (no model) | 2027-01-01, 3e6c44a |

**The model itself is not measured yet.** That costs money and needs the owner. Few cases
mean wide intervals: see [evals/README.md](evals/README.md) for what the numbers do not say.

## Limits

- Python only, and only the changed lines with some context. Large pull requests are reviewed
  in part, and the comment says so.
- A demo, not a service: one server, no support, no billing of users.
- The tests of a repository are never run by themselves, only the generated ones.
- What each protection does **not** cover is in [docs/security.md](docs/security.md).

## Try it

Needed: [uv](https://docs.astral.sh/uv/), Node.js 22.13 or newer, Docker Desktop. In PowerShell:

```powershell
Set-Location backend
uv sync
uv run poe test-up      # throwaway PostgreSQL and Redis for the tests
uv run poe test
uv run poe test-down

Set-Location ../frontend
npm.cmd ci
npm.cmd test
```

No account and no key are needed for this, and it costs nothing. How to run the whole
application is in [docs/development.md](docs/development.md).

## Built with

| Part | With |
|---|---|
| API and workers | Python 3.11, FastAPI, Pydantic, SQLAlchemy, Alembic, arq |
| Data | PostgreSQL 16, Redis 7 |
| AI | OpenAI Responses API (GPT-6 Luna), structured outputs, own evaluation |
| Analysis | ruff, bandit, detect-secrets |
| Dashboard | React, TypeScript, Vite, Tailwind, TanStack Query |
| Running code | Docker, Squid, gVisor (production) |
| Quality | pytest, mypy strict, Vitest, mutation checks, GitHub Actions |

## Read more

| | |
|---|---|
| [docs/security.md](docs/security.md) | what protects CodeSage, and what does not |
| [docs/privacy.md](docs/privacy.md) | which data there is, who gets it, when it is deleted |
| [docs/development.md](docs/development.md) | running it, and how each part works in detail |
| [docs/deploy.md](docs/deploy.md) | the way onto a server |
| [docs/runbook.md](docs/runbook.md) | what to do when something is wrong |
| [evals/README.md](evals/README.md) | how the reviews are measured |
| [NOTES.md](NOTES.md) | the log of every step, with decisions and mistakes |
