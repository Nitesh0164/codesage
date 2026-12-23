# CodeSage backend

Python 3.11 package `app` (src layout). Layers, in the only allowed call
direction:

    api -> services -> repositories -> models

`llm` is the only package that may talk to OpenAI. `core` holds settings,
logging and error handling.

## Commands (PowerShell, run inside `backend/`)

```powershell
uv sync            # create .venv and install the locked dependencies
uv run poe lint    # ruff check, ruff format --check, mypy --strict
uv run poe test    # pytest
uv run poe fmt     # apply formatting and safe lint fixes
```
