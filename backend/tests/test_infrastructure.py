"""Readiness service, connection factories, lifespan and the dev entry point.

Nothing here opens a network connection: creating an engine or a Redis
client is lazy, and the readiness checks are fakes.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

import app.__main__ as entry_point
from app.core.config import Settings
from app.core.database import create_engine
from app.core.redis_client import create_redis, ping_redis
from app.services.health import ReadinessReport, check_readiness

SettingsFactory = Callable[..., Settings]


# --- Readiness service -------------------------------------------------------


async def _ok() -> None:
    return None


async def _fails() -> None:
    raise OSError("connection refused")


async def _hangs() -> None:
    await asyncio.sleep(30)


async def test_report_is_ready_only_when_all_checks_pass() -> None:
    assert (await check_readiness({"a": _ok, "b": _ok})).ready is True
    assert (await check_readiness({"a": _ok, "b": _fails})).ready is False
    assert ReadinessReport(checks={}).ready is True


async def test_a_failing_check_does_not_hide_the_others() -> None:
    report = await check_readiness({"a": _fails, "b": _ok, "c": _fails})

    assert report.checks == {"a": False, "b": True, "c": False}


async def test_a_check_that_hangs_counts_as_failed_after_the_timeout() -> None:
    started = asyncio.get_running_loop().time()

    report = await check_readiness({"slow": _hangs, "fast": _ok}, 0.05)

    assert report.checks == {"slow": False, "fast": True}
    assert asyncio.get_running_loop().time() - started < 5


async def test_checks_run_at_the_same_time() -> None:
    async def takes_a_moment() -> None:
        await asyncio.sleep(0.2)

    started = asyncio.get_running_loop().time()
    await check_readiness({name: takes_a_moment for name in "abcde"})

    # Five checks of 0.2 s in sequence would take a full second.
    assert asyncio.get_running_loop().time() - started < 0.8


# --- Connection factories ----------------------------------------------------


def _application_defaults() -> Settings:
    """The APPLICATION's own settings: the ones `poe dev` runs with.

    Built directly, with dummy passwords, and never through
    ``make_settings``, which hands out the test services instead. They
    describe the development services, so the tests below only LOOK at the
    objects built from them. Building an engine or a Redis client opens no
    connection, and none of these tests sends anything.
    """
    return Settings(postgres_password="p" * 32, redis_password="r" * 32)


async def test_engine_targets_codesage_postgres_and_hides_the_password() -> None:
    settings = _application_defaults()
    engine = create_engine(settings)
    password = settings.postgres_password.get_secret_value()

    try:
        assert engine.url.drivername == "postgresql+asyncpg"
        assert (engine.url.host, engine.url.port) == ("127.0.0.1", 55432)
        assert (engine.url.username, engine.url.database) == ("codesage", "codesage")
        assert password not in str(engine.url)
        assert password not in repr(engine)
        assert engine.sync_engine.hide_parameters is True
    finally:
        await engine.dispose()


async def test_engine_is_built_from_the_settings_it_is_given(
    make_settings: SettingsFactory,
) -> None:
    # The factory has no target of its own: other settings, other engine.
    settings = make_settings()
    engine = create_engine(settings)
    password = settings.postgres_password.get_secret_value()

    try:
        assert (engine.url.host, engine.url.port) == (
            settings.postgres_host,
            settings.postgres_port,
        )
        assert (engine.url.username, engine.url.database) == (
            settings.postgres_user,
            settings.postgres_db,
        )
        assert engine.url.port != _application_defaults().postgres_port
        assert password not in str(engine.url)
        assert password not in repr(engine)
        assert engine.sync_engine.hide_parameters is True
    finally:
        await engine.dispose()


async def test_redis_client_targets_codesage_redis() -> None:
    client = create_redis(_application_defaults())
    connection_settings = client.connection_pool.connection_kwargs

    try:
        assert connection_settings["host"] == "127.0.0.1"
        assert connection_settings["port"] == 56379
        assert connection_settings["socket_timeout"] == 2.0
    finally:
        await client.aclose()


async def test_redis_client_is_built_from_the_settings_it_is_given(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()
    client = create_redis(settings)
    connection_settings = client.connection_pool.connection_kwargs

    try:
        assert connection_settings["host"] == settings.redis_host
        assert connection_settings["port"] == settings.redis_port
        assert connection_settings["port"] != _application_defaults().redis_port
        assert connection_settings["socket_timeout"] == 2.0
    finally:
        await client.aclose()


async def test_ping_redis_awaits_the_reply_and_propagates_failures() -> None:
    class FakeRedis:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.pings = 0

        async def ping(self) -> bool:
            self.pings += 1
            if self.error:
                raise self.error
            return True

    healthy = FakeRedis()
    await ping_redis(healthy)  # type: ignore[arg-type]
    assert healthy.pings == 1

    with pytest.raises(ConnectionError):
        await ping_redis(FakeRedis(ConnectionError()))  # type: ignore[arg-type]


async def test_lifespan_creates_and_disposes_the_connections(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.engine, AsyncEngine)
        assert isinstance(app.state.redis, Redis)
    # Leaving the block ran the shutdown half without an error.


# --- Dev entry point (`python -m app`) -----------------------------------------


def test_entry_point_starts_uvicorn_without_access_log(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run(target: str, **kwargs: Any) -> None:
        calls.append({"target": target, **kwargs})

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setattr(entry_point, "get_settings", lambda: make_settings())

    entry_point.main()

    (call,) = calls
    assert call["target"] == "app.main:create_app"
    assert call["factory"] is True
    assert (call["host"], call["port"]) == ("127.0.0.1", 8100)
    # The two settings that keep query strings out of the output.
    assert call["access_log"] is False
    assert call["proxy_headers"] is False
    assert call["log_config"] is None
    # Auto-reload is a local convenience only.
    assert call["reload"] is False


def test_entry_point_reloads_only_our_package_locally(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda target, **kw: calls.append(kw))
    monkeypatch.setattr(
        entry_point, "get_settings", lambda: make_settings(app_env="local")
    )

    entry_point.main()

    assert calls[0]["reload"] is True
    (reload_dir,) = calls[0]["reload_dirs"]
    assert reload_dir.replace("\\", "/").endswith("src/app")


def test_entry_point_reports_bad_configuration_without_the_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    short = "short-recognisable-password"
    monkeypatch.setenv("POSTGRES_PASSWORD", short)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)
    monkeypatch.setenv("LLM_REASONING_EFFORT_REVIEW", "xhigh")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("must not start"))

    with pytest.raises(SystemExit) as caught:
        entry_point.main()

    assert caught.value.code == 1
    output = capsys.readouterr()
    assert "postgres_password" in output.err
    assert "llm_reasoning_effort_review" in output.err
    assert short not in output.err + output.out
