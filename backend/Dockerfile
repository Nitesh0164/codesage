# syntax=docker/dockerfile:1
#
# CodeSage backend image. Minimal on purpose: Phase 0.4 needs it to prove, in
# CI, that every locked dependency installs and imports on linux/arm64 (the
# production CPU). Phase 13.1 turns it into the hardened production image.
#
# Two stages:
#   builder  has uv and installs the dependencies into /app/.venv
#   runtime  receives only that folder: no uv, no build tools, no lockfile
#
# The build context is backend/ and .dockerignore lets in four things only
# (pyproject.toml, uv.lock, README.md, src/), so no .env, key or test file
# can end up in a layer.

# Exact versions, never a floating tag such as `python:3.11-slim`: a pull can
# then never move a tag another local project was built from.
FROM python:3.11.18-slim-trixie AS builder

# uv is a single static binary; copy it from its official image.
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /bin/uv

# - compile .pyc files now, so the container starts faster
# - copy packages instead of hardlinking into a cache that is not shipped
# - use the image's Python 3.11, never download another interpreter
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, in their own layer: Docker reuses this layer until
# pyproject.toml or uv.lock change, so a code change does not reinstall them.
# `--locked` fails the build if uv.lock does not match pyproject.toml.
# `--no-dev` leaves out ruff, mypy, pytest and the other developer tools.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

# Then our own code, installed as a normal (non-editable) package.
COPY src ./src
RUN uv sync --locked --no-dev --no-editable


FROM python:3.11.18-slim-trixie AS runtime

# A dedicated user without a home directory or a login shell. If the process
# is ever compromised, it is not root inside the container.
RUN groupadd --system --gid 10001 codesage \
    && useradd --system --uid 10001 --gid 10001 --no-create-home \
       --shell /usr/sbin/nologin codesage

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv

# - the virtual environment's python comes first on PATH
# - log lines appear immediately instead of sitting in a buffer
# - inside a container the server must listen on all interfaces; the port is
#   not published, only the reverse proxy on the same Docker network reaches it
# No secret is set here: passwords arrive as environment variables at run time.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_ENV=production \
    LOG_FORMAT=json \
    API_HOST=0.0.0.0

USER 10001:10001

# Build-time self-check, as the unprivileged user: the build fails if our
# package or one of its compiled dependencies (asyncpg, pydantic-core) does
# not import on this CPU architecture. This is the arm64 check in CI.
RUN python -c "import platform, asyncpg, pydantic_core, app.main; print('import ok:', app.__version__, platform.machine())"

EXPOSE 8100

CMD ["python", "-m", "app"]
