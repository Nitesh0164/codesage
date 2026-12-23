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

Local ports: PostgreSQL 55432, Redis 56379, API 8100, frontend 5174.
