"""The guard that keeps every connection of the test process on the test services.

No test here needs a running database or Redis. The lowest step of a
connection (asyncio's and the socket module's "connect") is replaced by a
recorder, so nothing can leave the process even if the guard were broken, and
every test can show whether a connection attempt got that far.

Targets that must be refused are port 9 on this machine (nothing listens
there), a host name that cannot exist, or a socket path. The real development
services are never named.
"""

import asyncio
import importlib
import os
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import asyncpg.connect_utils  # type: ignore[import-untyped]
import httpx
import pytest
import redis
import redis.asyncio
from arq.connections import create_pool as create_arq_pool

from app.core.config import Settings
from app.core.database import create_engine, ping_database
from app.core.redis_client import create_redis
from app.jobs.queue import create_job_queue, redis_settings_from
from app.main import create_app
from app.services.health import check_readiness
from support import connection_guard
from support.connection_guard import (
    CHOKEPOINTS,
    Chokepoint,
    ConnectionGuardError,
    Refusal,
    expecting_refusals,
    refusals,
    take_unexpected_refusals,
)
from support.database import (
    TEST_DB_HOST,
    TEST_DB_NAME,
    TEST_DB_PORT,
    TEST_DB_USER,
    UnsafeTestDatabaseError,
)
from support.redis import TEST_REDIS_HOST, TEST_REDIS_PORT, UnsafeTestRedisError

SettingsFactory = Callable[..., Settings]

NOWHERE = "127.0.0.1"
NOWHERE_PORT = 9
OTHER_HOST = "db.example.invalid"

# DUMMY, TEST-ONLY VALUE - not a secret. Must never show up in a message.
# pragma: allowlist nextline secret
DUMMY_PASSWORD = "dummy-test-only-guard-password-00000000"

ALLOWED_PG: dict[str, Any] = {
    "host": TEST_DB_HOST,
    "port": TEST_DB_PORT,
    "user": TEST_DB_USER,
    "database": TEST_DB_NAME,
    "password": DUMMY_PASSWORD,
}
ALLOWED_REDIS: dict[str, Any] = {
    "host": TEST_REDIS_HOST,
    "port": TEST_REDIS_PORT,
    "db": 0,
    "password": DUMMY_PASSWORD,
}


class DialledError(Exception):
    """Raised by the recorder in place of opening a connection."""


@dataclass
class Wire:
    """Every connection attempt that got past the libraries."""

    dials: list[tuple[Any, ...]] = field(default_factory=list)

    def dial(self, *target: Any) -> None:
        self.dials.append(target)
        raise DialledError


@pytest.fixture
def libraries() -> Iterator[pytest.MonkeyPatch]:
    """The libraries without the guard, and a way to patch them.

    conftest may have installed the guard for the whole run. It is taken off
    here and put back afterwards. The fixture has a MonkeyPatch of its own:
    pytest's shared one is undone after this fixture, and the guard would then
    be put back on top of a test's patches.
    """
    was_installed = connection_guard.is_installed()
    connection_guard.uninstall()
    try:
        with pytest.MonkeyPatch.context() as patch:
            try:
                yield patch
            finally:
                connection_guard.uninstall()
    finally:
        if was_installed:
            connection_guard.install()


def _record_dials(patch: pytest.MonkeyPatch) -> Wire:
    """Replace the lowest step of a connection. Needs a running event loop."""
    recorder = Wire()

    async def tcp(_loop: Any, _factory: Any, *target: Any, **_: Any) -> None:
        recorder.dial(*target)

    async def unix(_loop: Any, _factory: Any, path: Any = None, **_: Any) -> None:
        recorder.dial(path)

    async def open_unix(path: Any = None, **_: Any) -> None:
        recorder.dial(path)

    def lookup(*target: Any, **_: Any) -> None:
        recorder.dial(*target[:2])

    def connect(_socket: Any, address: Any) -> None:
        recorder.dial(address)

    # asyncio, used by asyncpg and by the asyncio Redis client. Windows has no
    # unix sockets, hence raising=False.
    loop_class = type(asyncio.get_running_loop())
    patch.setattr(loop_class, "create_connection", tcp, raising=False)
    patch.setattr(loop_class, "create_unix_connection", unix, raising=False)
    patch.setattr(asyncio, "open_unix_connection", open_unix, raising=False)
    # Plain sockets, used by the sync Redis client.
    patch.setattr(socket, "getaddrinfo", lookup)
    patch.setattr(socket.socket, "connect", connect, raising=False)
    # The developer's shell must not influence what asyncpg resolves.
    for name in [name for name in os.environ if name.startswith("PG")]:
        patch.delenv(name)
    return recorder


@pytest.fixture
async def wire(libraries: pytest.MonkeyPatch) -> AsyncIterator[Wire]:
    """The guard on top of the real libraries, on top of a recorder."""
    recorder = _record_dials(libraries)
    connection_guard.install()
    yield recorder


async def _refused(
    open_connection: Callable[[], Awaitable[Any]],
    error: type[Exception],
    wire: Wire,
) -> Refusal:
    """Run it; it must be refused once, before any connection attempt."""
    before = refusals()
    with expecting_refusals() as caught, pytest.raises(error) as raised:
        await open_connection()
    assert wire.dials == []
    assert len(caught) == 1
    assert str(raised.value) == str(caught[0])
    assert f"{caught[0].part} is {caught[0].found}" in str(raised.value)
    assert DUMMY_PASSWORD not in str(raised.value)
    assert DUMMY_PASSWORD not in repr(caught[0])
    # The block consumed it: nothing is left for the "unexpected" list.
    assert refusals() == before
    return caught[0]


# --- PostgreSQL --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "part"),
    [
        ({"host": OTHER_HOST}, "host"),
        # The same machine under another name is not on the list either.
        ({"host": "localhost"}, "host"),
        ({"port": NOWHERE_PORT}, "port"),
        ({"user": "somebody"}, "user"),
        ({"database": "something"}, "database"),
        ({"host": "/run/postgresql"}, "unix socket"),
        # These replace user and database on their way to the server.
        ({"server_settings": {"user": "somebody"}}, "server_settings['user']"),
        (
            {"server_settings": {"database": "something"}},
            "server_settings['database']",
        ),
    ],
)
async def test_asyncpg_with_arguments_is_refused(
    wire: Wire, override: dict[str, Any], part: str
) -> None:
    arguments = {**ALLOWED_PG, **override}
    refusal = await _refused(
        lambda: asyncpg.connect(**arguments), UnsafeTestDatabaseError, wire
    )
    assert (refusal.kind, refusal.part) == ("PostgreSQL", part)


async def test_asyncpg_with_a_dsn_is_refused(wire: Wire) -> None:
    dsn = f"postgresql://{TEST_DB_USER}:{DUMMY_PASSWORD}@{OTHER_HOST}/{TEST_DB_NAME}"
    refusal = await _refused(
        lambda: asyncpg.connect(dsn), UnsafeTestDatabaseError, wire
    )
    assert (refusal.part, refusal.found) == ("host", repr(OTHER_HOST))


@pytest.mark.parametrize(
    ("variable", "value", "part"),
    [
        ("PGHOST", OTHER_HOST, "host"),
        ("PGPORT", str(NOWHERE_PORT), "port"),
        ("PGUSER", "somebody", "user"),
        ("PGDATABASE", "something", "database"),
    ],
)
async def test_asyncpg_with_a_target_from_the_environment_is_refused(
    wire: Wire,
    libraries: pytest.MonkeyPatch,
    variable: str,
    value: str,
    part: str,
) -> None:
    libraries.setenv("PGHOST", TEST_DB_HOST)
    libraries.setenv("PGPORT", str(TEST_DB_PORT))
    libraries.setenv("PGUSER", TEST_DB_USER)
    libraries.setenv("PGDATABASE", TEST_DB_NAME)
    libraries.setenv("PGPASSWORD", DUMMY_PASSWORD)
    libraries.setenv(variable, value)
    refusal = await _refused(asyncpg.connect, UnsafeTestDatabaseError, wire)
    assert refusal.part == part


async def test_asyncpg_without_any_target_is_refused(wire: Wire) -> None:
    # The library's own defaults: "localhost", or a unix socket on Linux.
    await _refused(
        lambda: asyncpg.connect(password=DUMMY_PASSWORD), UnsafeTestDatabaseError, wire
    )


async def test_an_asyncpg_pool_is_refused(wire: Wire) -> None:
    arguments = {**ALLOWED_PG, "port": NOWHERE_PORT}

    async def open_pool() -> None:
        await asyncpg.create_pool(**arguments, min_size=1, max_size=1)

    refusal = await _refused(open_pool, UnsafeTestDatabaseError, wire)
    assert refusal.part == "port"


async def test_a_second_address_is_checked_as_well(
    wire: Wire, libraries: pytest.MonkeyPatch
) -> None:
    # asyncpg accepts several hosts and tries the next one when a host does
    # not answer. The first one here is allowed, the second one is not.
    async def no_answer(_loop: Any, _factory: Any, *target: Any, **_: Any) -> None:
        wire.dials.append(target)
        raise ConnectionRefusedError

    loop_class = type(asyncio.get_running_loop())
    libraries.setattr(loop_class, "create_connection", no_answer)
    arguments = {**ALLOWED_PG, "host": [TEST_DB_HOST, OTHER_HOST]}
    with expecting_refusals() as caught, pytest.raises(UnsafeTestDatabaseError):
        await asyncpg.connect(**arguments)
    assert [refusal.found for refusal in caught] == [repr(OTHER_HOST)]
    assert set(wire.dials) == {(TEST_DB_HOST, TEST_DB_PORT)}


@pytest.mark.parametrize(
    ("override", "part"),
    [
        ({"postgres_host": OTHER_HOST}, "host"),
        ({"postgres_port": NOWHERE_PORT}, "port"),
        ({"postgres_user": "somebody"}, "user"),
        ({"postgres_db": "something"}, "database"),
    ],
)
async def test_an_engine_of_the_app_is_refused(
    wire: Wire, make_settings: SettingsFactory, override: dict[str, Any], part: str
) -> None:
    values: dict[str, Any] = {
        "postgres_host": TEST_DB_HOST,
        "postgres_port": TEST_DB_PORT,
        "postgres_user": TEST_DB_USER,
        "postgres_db": TEST_DB_NAME,
        "postgres_password": DUMMY_PASSWORD,
        **override,
    }
    engine = create_engine(make_settings(**values))
    try:
        refusal = await _refused(
            lambda: ping_database(engine), UnsafeTestDatabaseError, wire
        )
    finally:
        await engine.dispose()
    assert refusal.part == part


async def test_the_test_database_is_dialled(wire: Wire) -> None:
    with expecting_refusals() as caught, pytest.raises(DialledError):
        await asyncpg.connect(**ALLOWED_PG)
    assert caught == []
    assert wire.dials == [(TEST_DB_HOST, TEST_DB_PORT)]


async def test_an_allowed_call_reaches_asyncpg_unchanged(
    libraries: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    connection = object()

    async def record(*, addr: Any, params: Any, **others: Any) -> object:
        calls.append({"addr": addr, "params": params, **others})
        return connection

    libraries.setattr(asyncpg.connect_utils, "_connect_addr", record)
    connection_guard.install()
    guarded: Any = asyncpg.connect_utils._connect_addr

    params = asyncpg.connect_utils._ConnectionParameters(
        user=TEST_DB_USER,
        password=DUMMY_PASSWORD,
        database=TEST_DB_NAME,
        ssl=None,
        sslmode=None,
        ssl_negotiation=None,
        server_settings={"application_name": "guard-test"},
        target_session_attrs=None,
        krbsrvname=None,
        gsslib=None,
    )
    arguments = {
        "addr": (TEST_DB_HOST, TEST_DB_PORT),
        "params": params,
        "loop": object(),
        "config": object(),
        "connection_class": object(),
        "record_class": object(),
    }
    assert await guarded(**arguments) is connection
    assert calls == [arguments]
    assert calls[0]["params"] is params


# --- Redis -------------------------------------------------------------------------


async def _ping_async(client: Any) -> None:
    try:
        await client.ping()
    finally:
        await client.aclose()


async def _ping_sync(client: Any) -> None:
    client.ping()


# Both clients take the same arguments; only the way to use them differs.
REDIS_CLIENTS = pytest.mark.parametrize(
    ("library", "ping"),
    [
        pytest.param(redis.asyncio, _ping_async, id="asyncio"),
        pytest.param(redis, _ping_sync, id="sync"),
    ],
)


@REDIS_CLIENTS
@pytest.mark.parametrize(
    ("override", "part"),
    [
        ({"host": OTHER_HOST}, "host"),
        ({"host": "localhost"}, "host"),
        ({"port": NOWHERE_PORT}, "port"),
        ({"db": 1}, "db"),
        ({"port": NOWHERE_PORT, "ssl": True}, "port"),
        ({"unix_socket_path": "/run/redis.sock"}, "unix socket"),
    ],
)
async def test_a_redis_client_is_refused(
    wire: Wire, library: Any, ping: Any, override: dict[str, Any], part: str
) -> None:
    client = library.Redis(**{**ALLOWED_REDIS, **override})
    refusal = await _refused(lambda: ping(client), UnsafeTestRedisError, wire)
    assert (refusal.kind, refusal.part) == ("Redis", part)


@REDIS_CLIENTS
async def test_a_redis_client_from_a_url_is_refused(
    wire: Wire, library: Any, ping: Any
) -> None:
    client = library.Redis.from_url(
        f"redis://:{DUMMY_PASSWORD}@{NOWHERE}:{NOWHERE_PORT}/0"
    )
    refusal = await _refused(lambda: ping(client), UnsafeTestRedisError, wire)
    assert refusal.part == "port"


@REDIS_CLIENTS
async def test_a_connection_class_with_its_own_connect_is_refused(
    wire: Wire, library: Any, ping: Any
) -> None:
    # It skips the guarded `connect` and calls the inner step directly.
    class Shortcut(library.Connection):  # type: ignore[misc]
        def connect(self) -> Any:
            return self._connect()

    pool = library.ConnectionPool(
        connection_class=Shortcut, **{**ALLOWED_REDIS, "port": NOWHERE_PORT}
    )
    client = library.Redis(connection_pool=pool)
    refusal = await _refused(lambda: ping(client), UnsafeTestRedisError, wire)
    assert refusal.part == "port"


@REDIS_CLIENTS
async def test_a_connection_class_without_an_address_is_refused(
    wire: Wire, library: Any, ping: Any
) -> None:
    class Unknown(library.connection.AbstractConnection):  # type: ignore[misc]
        def repr_pieces(self) -> list[Any]:
            return []

        def _host_error(self) -> str:
            return ""

        def _connect(self) -> Any:
            raise AssertionError("the guard must refuse before this")

    pool = library.ConnectionPool(connection_class=Unknown)
    client = library.Redis(connection_pool=pool)
    refusal = await _refused(lambda: ping(client), UnsafeTestRedisError, wire)
    assert (refusal.part, refusal.found) == ("connection class", "'Unknown'")


async def test_the_redis_clients_of_the_app_are_refused(
    wire: Wire, make_settings: SettingsFactory
) -> None:
    settings = make_settings(redis_port=NOWHERE_PORT, redis_password=DUMMY_PASSWORD)
    client = create_redis(settings)
    queue = create_job_queue(settings)
    try:
        for open_connection in (
            client.ping,
            lambda: queue.enqueue_access_sync(1),
            # What the arq worker does when it starts.
            lambda: create_arq_pool(redis_settings_from(settings)),
        ):
            refusal = await _refused(open_connection, UnsafeTestRedisError, wire)
            assert refusal.part == "port"
    finally:
        await queue.aclose()
        await client.aclose()


async def test_the_test_redis_is_dialled(wire: Wire) -> None:
    with expecting_refusals() as caught:
        # The asyncio client wraps every error of the connect step.
        with pytest.raises(redis.ConnectionError) as wrapped:
            await _ping_async(redis.asyncio.Redis(**ALLOWED_REDIS))
        with pytest.raises(DialledError):
            await _ping_sync(redis.Redis(**ALLOWED_REDIS))
    assert isinstance(wrapped.value.__cause__, DialledError)
    assert caught == []
    assert wire.dials == [(TEST_REDIS_HOST, TEST_REDIS_PORT)] * 2


async def test_without_the_guard_the_recorder_sees_the_attempt(wire: Wire) -> None:
    # The counter-check: "nothing was dialled" in the tests above is only
    # worth something if the recorder does notice an unguarded attempt.
    connection_guard.uninstall()
    with pytest.raises(DialledError):
        await asyncpg.connect(**{**ALLOWED_PG, "port": NOWHERE_PORT})
    with pytest.raises(redis.ConnectionError):
        await _ping_async(redis.asyncio.Redis(host=NOWHERE, port=NOWHERE_PORT))
    with pytest.raises(DialledError):
        await _ping_sync(redis.Redis(host=NOWHERE, port=NOWHERE_PORT))
    assert wire.dials == [(NOWHERE, NOWHERE_PORT)] * 3


# --- Remembering refusals ----------------------------------------------------------


async def test_a_swallowed_refusal_is_still_reported(
    wire: Wire, make_settings: SettingsFactory
) -> None:
    before = len(refusals())
    engine = create_engine(make_settings(postgres_port=NOWHERE_PORT))
    try:
        # The readiness check turns every error into "not ready".
        report = await check_readiness({"database": lambda: ping_database(engine)})
    finally:
        await engine.dispose()
    assert report.ready is False
    assert wire.dials == []

    expected = Refusal(kind="PostgreSQL", part="port", found=str(NOWHERE_PORT))
    assert take_unexpected_refusals()[before:] == (expected,)
    # Taken means gone: the next test starts with a clean list.
    assert refusals() == ()


async def test_nested_blocks_keep_their_own_refusals(wire: Wire) -> None:
    async def knock(port: int) -> None:
        with pytest.raises(UnsafeTestRedisError):
            await _ping_async(redis.asyncio.Redis(host=TEST_REDIS_HOST, port=port))

    before = refusals()
    with expecting_refusals() as outer:
        with expecting_refusals() as inner:
            await knock(NOWHERE_PORT)
        await knock(1)
    assert [refusal.found for refusal in inner] == ["9"]
    assert [refusal.found for refusal in outer] == ["1"]
    assert refusals() == before


async def test_a_refusal_can_look_like_an_outage(
    wire: Wire, make_settings: SettingsFactory
) -> None:
    # For tests about a service that is down: the app sees the error a dead
    # service causes, and still nothing is dialled.
    before = refusals()
    settings = make_settings(postgres_port=NOWHERE_PORT, redis_port=NOWHERE_PORT)
    engine = create_engine(settings)
    try:
        with expecting_refusals(as_outage=True) as caught:
            with pytest.raises(ConnectionRefusedError):
                await ping_database(engine)
            with pytest.raises(redis.ConnectionError):
                await _ping_async(create_redis(settings))
    finally:
        await engine.dispose()
    assert {(refusal.kind, refusal.part) for refusal in caught} == {
        ("PostgreSQL", "port"),
        ("Redis", "port"),
    }
    assert wire.dials == []
    assert refusals() == before


async def test_a_connection_string_in_the_wrong_place_is_not_printed(
    wire: Wire,
) -> None:
    client = redis.asyncio.Redis(host=f"redis://:{DUMMY_PASSWORD}@{OTHER_HOST}")
    refusal = await _refused(lambda: _ping_async(client), UnsafeTestRedisError, wire)
    assert refusal.part == "host"
    assert "not shown" in refusal.found


# --- Installing --------------------------------------------------------------------


def _current() -> list[Any]:
    return [vars(point.place())[point.name] for point in CHOKEPOINTS]


def test_installing_twice_is_harmless(libraries: pytest.MonkeyPatch) -> None:
    originals = _current()
    connection_guard.install()
    once = _current()
    assert all(new is not old for new, old in zip(once, originals, strict=True))
    connection_guard.install()
    assert _current() == once
    # One uninstall is enough to get the original functions back.
    connection_guard.uninstall()
    assert _current() == originals
    assert not connection_guard.is_installed()


@pytest.mark.parametrize("point", CHOKEPOINTS, ids=str)
def test_a_missing_chokepoint_stops_the_installation(
    libraries: pytest.MonkeyPatch, point: Chokepoint
) -> None:
    others = [other for other in CHOKEPOINTS if other is not point]
    before = [vars(other.place())[other.name] for other in others]
    libraries.delattr(point.place(), point.name)
    with pytest.raises(ConnectionGuardError, match=str(point)):
        connection_guard.install()
    # All or nothing: no half-installed guard that looks like a whole one.
    assert not connection_guard.is_installed()
    assert [vars(other.place())[other.name] for other in others] == before


def test_a_changed_asyncpg_stops_the_installation(
    libraries: pytest.MonkeyPatch,
) -> None:
    async def renamed(*, address: Any, params: Any) -> None: ...

    with libraries.context() as patch:
        patch.setattr(asyncpg.connect_utils, "_connect_addr", renamed)
        with pytest.raises(ConnectionGuardError, match="'addr'"):
            connection_guard.install()
    libraries.delattr(asyncpg.connect_utils, "_ConnectionParameters")
    with pytest.raises(ConnectionGuardError, match="_ConnectionParameters"):
        connection_guard.install()
    assert not connection_guard.is_installed()


# --- The guard as conftest.py installs it ------------------------------------------
#
# The tests above take the guard off and put it back. These use it as every
# ordinary test does: installed once when conftest.py was imported, and watched
# by the autouse fixture `_fail_on_refused_connections`.


def test_the_guard_is_active_in_an_ordinary_test() -> None:
    # Without asking for any fixture. This notices if conftest.py ever stops
    # installing the guard.
    assert connection_guard.is_installed()
    for function in _current():
        assert function.__module__ != connection_guard.__name__  # functools.wraps
        assert function.__globals__["__name__"] == connection_guard.__name__


@pytest.fixture
async def dialled(monkeypatch: pytest.MonkeyPatch) -> Wire:
    """A recorder below the guard of conftest.py, which stays in place."""
    return _record_dials(monkeypatch)


@pytest.mark.parametrize(
    ("override", "part"),
    [
        ({"postgres_port": NOWHERE_PORT}, "port"),
        ({"postgres_host": OTHER_HOST}, "host"),
    ],
)
async def test_an_app_on_another_database_cannot_connect(
    dialled: Wire,
    make_settings: SettingsFactory,
    override: dict[str, Any],
    part: str,
) -> None:
    app = create_app(make_settings(**override))
    async with app.router.lifespan_context(app):
        refusal = await _refused(
            lambda: ping_database(app.state.engine), UnsafeTestDatabaseError, dialled
        )
    assert (refusal.kind, refusal.part) == ("PostgreSQL", part)
    assert dialled.dials == []


@pytest.mark.parametrize(
    ("override", "part"),
    [({"redis_port": NOWHERE_PORT}, "port"), ({"redis_host": OTHER_HOST}, "host")],
)
async def test_an_app_on_another_redis_cannot_connect(
    dialled: Wire,
    make_settings: SettingsFactory,
    override: dict[str, Any],
    part: str,
) -> None:
    app = create_app(make_settings(**override))
    async with app.router.lifespan_context(app):
        refusal = await _refused(app.state.redis.ping, UnsafeTestRedisError, dialled)
    assert (refusal.kind, refusal.part) == ("Redis", part)
    assert dialled.dials == []


def _around_a_test(request: pytest.FixtureRequest) -> Iterator[None]:
    """A second run of conftest's own autouse fixture, started by hand.

    The first ``next()`` is the setup, the second one the teardown. This is
    the very function pytest runs, so the test sees the real behaviour without
    having to fail itself.
    """
    (definition,) = (
        request._fixturemanager.getfixturedefs(
            "_fail_on_refused_connections", request.node
        )
        or ()
    )
    around: Iterator[None] = definition.func()
    next(around)
    return around


async def test_a_test_with_a_swallowed_refusal_fails(
    request: pytest.FixtureRequest, dialled: Wire, make_settings: SettingsFactory
) -> None:
    around = _around_a_test(request)
    app = create_app(make_settings(postgres_port=NOWHERE_PORT, redis_port=NOWHERE_PORT))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/api/v1/ready")
    # The app copes: a plain "not ready". A test that checks only this is
    # green, although the app knocked on two wrong doors.
    assert response.status_code == 503
    assert response.json()["checks"] == {"postgres": "failed", "redis": "failed"}
    assert dialled.dials == []

    with pytest.raises(pytest.fail.Exception) as failed:
        next(around)
    message = str(failed.value)
    assert "PostgreSQL connection from a test: port is 9" in message
    assert "Redis connection from a test: port is 9" in message
    # It says how to put it right, too.
    assert "make_settings()" in message
    assert "expecting_refusals()" in message
    # Reported once: the next test is not blamed for it.
    assert refusals() == ()


async def test_a_test_that_expects_its_refusal_passes(
    request: pytest.FixtureRequest, dialled: Wire, make_settings: SettingsFactory
) -> None:
    around = _around_a_test(request)
    engine = create_engine(make_settings(postgres_port=NOWHERE_PORT))
    try:
        await _refused(lambda: ping_database(engine), UnsafeTestDatabaseError, dialled)
    finally:
        await engine.dispose()
    # The generator ends without raising: the test is not failed.
    assert next(around, "ended") == "ended"


def _assert_the_loss_is_reported(around: Iterator[None], *lost: Chokepoint) -> None:
    """End the test ``around`` stands for: it fails, and the guard is whole."""
    with pytest.raises(pytest.fail.Exception, match="did not put it back") as failed:
        next(around)
    for point in CHOKEPOINTS:
        assert (str(point) in str(failed.value)) is (point in lost)
    assert connection_guard.is_installed()


def test_a_test_that_loses_the_guard_fails_and_the_guard_is_back(
    request: pytest.FixtureRequest, libraries: pytest.MonkeyPatch
) -> None:
    connection_guard.install()
    around = _around_a_test(request)
    connection_guard.uninstall()
    assert not connection_guard.is_installed()
    _assert_the_loss_is_reported(around, *CHOKEPOINTS)


def test_a_guard_lost_before_a_test_stops_that_test(
    request: pytest.FixtureRequest, libraries: pytest.MonkeyPatch
) -> None:
    # As if the import of a test module had taken it off: without the check
    # before the test, this test would run unguarded.
    assert not connection_guard.is_installed()
    with pytest.raises(pytest.fail.Exception, match="ran before this test"):
        _around_a_test(request)
    assert connection_guard.is_installed()
    # The next one runs.
    assert next(_around_a_test(request), "ended") == "ended"


@pytest.mark.parametrize("point", CHOKEPOINTS, ids=str)
def test_a_test_that_puts_an_original_function_back_fails(
    request: pytest.FixtureRequest, libraries: pytest.MonkeyPatch, point: Chokepoint
) -> None:
    originals = _current()
    connection_guard.install()
    around = _around_a_test(request)
    # By plain assignment, behind the guard's back.
    original = vars(point.place())[point.name].__wrapped__
    setattr(point.place(), point.name, original)
    assert connection_guard.unguarded() == (point,)
    assert not connection_guard.is_installed()

    _assert_the_loss_is_reported(around, point)
    # Every function is wrapped exactly once, and can be unwrapped again.
    assert [function.__wrapped__ for function in _current()] == originals
    connection_guard.uninstall()
    assert _current() == originals


def test_uninstalling_leaves_a_function_of_somebody_else_alone(
    libraries: pytest.MonkeyPatch,
) -> None:
    async def newer(*, addr: Any, params: Any) -> None: ...

    connection_guard.install()
    # On top of the guard, like the new function after a reload. Writing the
    # remembered original over it would mix old and new code.
    with libraries.context() as patch:
        patch.setattr(asyncpg.connect_utils, "_connect_addr", newer)
        connection_guard.uninstall()
        assert asyncpg.connect_utils._connect_addr is newer
        # Bare again before the patch is undone, or the wrapper would return.
        patch.undo()
        wrapper: Any = asyncpg.connect_utils._connect_addr
        asyncpg.connect_utils._connect_addr = wrapper.__wrapped__


@pytest.fixture
def reload_module(
    libraries: pytest.MonkeyPatch,
) -> Iterator[Callable[[str], None]]:
    """``importlib.reload`` for a driver module, undone after the test.

    A reload gives the module new functions and classes while the rest of the
    library keeps the old ones. The other tests must not inherit that mix.
    """
    modules = [sys.modules[name] for name in {point.module for point in CHOKEPOINTS}]
    before = [(module, dict(vars(module))) for module in modules]

    def _reload(name: str) -> None:
        importlib.reload(sys.modules[name])

    try:
        yield _reload
    finally:
        # The guard goes first: what was saved are the bare functions.
        connection_guard.uninstall()
        for module, content in before:
            vars(module).update(content)


@pytest.mark.parametrize("name", sorted({point.module for point in CHOKEPOINTS}))
def test_a_test_that_reloads_a_driver_module_fails(
    request: pytest.FixtureRequest, reload_module: Callable[[str], None], name: str
) -> None:
    connection_guard.install()
    around = _around_a_test(request)
    old_places = [point.place() for point in CHOKEPOINTS]
    reload_module(name)
    lost = [point for point in CHOKEPOINTS if point.module == name]
    fresh = [vars(point.place())[point.name] for point in lost]
    assert connection_guard.unguarded() == tuple(lost)

    _assert_the_loss_is_reported(around, *lost)
    # The functions of the reloaded module are guarded, not replaced by those
    # from before the reload.
    guarded = [vars(point.place())[point.name] for point in lost]
    assert [function.__wrapped__ for function in guarded] == fresh
    # A class from before the reload, which the library still uses, too.
    for point, place in zip(CHOKEPOINTS, old_places, strict=True):
        code = vars(place)[point.name].__globals__["__name__"]
        assert code == connection_guard.__name__


async def test_after_a_repair_connections_are_refused_again(
    request: pytest.FixtureRequest,
    wire: Wire,
    reload_module: Callable[[str], None],
) -> None:
    async def knock_postgres() -> None:
        await asyncpg.connect(**{**ALLOWED_PG, "port": NOWHERE_PORT})

    async def knock_redis() -> None:
        await _ping_async(redis.asyncio.Redis(host=NOWHERE, port=NOWHERE_PORT))

    around = _around_a_test(request)
    reload_module("asyncpg.connect_utils")
    for point in CHOKEPOINTS:
        if point.module == "redis.asyncio.connection":
            guarded = vars(point.place())[point.name]
            setattr(point.place(), point.name, guarded.__wrapped__)
    # The guard is really off: both attempts get as far as the recorder.
    with pytest.raises(DialledError):
        await knock_postgres()
    with pytest.raises(redis.ConnectionError):
        await knock_redis()
    assert wire.dials == [(NOWHERE, NOWHERE_PORT)] * 2
    wire.dials.clear()

    with pytest.raises(pytest.fail.Exception, match="did not put it back"):
        next(around)
    await _refused(knock_postgres, UnsafeTestDatabaseError, wire)
    await _refused(knock_redis, UnsafeTestRedisError, wire)


def test_the_check_for_refusals_is_torn_down_last(
    request: pytest.FixtureRequest,
) -> None:
    # Fixtures are torn down in the opposite order of their setup. Being set
    # up first, the check also sees what the other fixtures do at their end.
    name = "_fail_on_refused_connections"
    order = request.fixturenames
    check = order.index(name)
    for other in ("_isolate_settings", "http_mock", "monkeypatch"):
        assert check < order.index(other)

    # pytest orders autouse fixtures by name, so a new one could slip in front.
    # Each has to ask for the check itself; then its name does not matter.
    manager = request._fixturemanager
    others = set(manager._getautousenames(request.node)) - {name}
    assert others >= {"_isolate_settings", "http_mock"}
    for other in others:
        for definition in manager.getfixturedefs(other, request.node) or ():
            # One that lives longer than a test (pytest-asyncio has one) is
            # always set up earlier and cannot ask for it.
            if definition.scope == "function":
                assert name in definition.argnames, f"{other} must ask for {name}"
