"""The guard around every PostgreSQL and Redis connection of the test process.

``support/database.py`` and ``support/redis.py`` check the target inside the
fixtures ``db_engine`` and ``redis_client``. A connection opened any other way
(the app's own engine, a pool, a client built by hand) never passes those
checks. This module closes that gap: ``install()`` puts a check in front of
the few library functions that EVERY such connection goes through. The check
runs before a socket is opened.

It is an allowlist. Only the throwaway test services, exactly as the constants
in ``support/database.py`` and ``support/redis.py`` describe them, are let
through. Settings and environment variables are never consulted, because a
wrong value in one of those is the very mistake this guard is for.

Every refusal is raised AND remembered. Application code may catch the
exception (a readiness check turns any error into "not ready"), and the test
would stay green. ``take_unexpected_refusals()`` lets a fixture fail such a
test all the same.

What it does not cover: other processes (a test that starts a subprocess), and
drivers other than asyncpg and redis-py. The project uses no other driver.
"""

import functools
import importlib
import inspect
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from redis.exceptions import ConnectionError as RedisConnectionError

from support.database import (
    TEST_DB_HOST,
    TEST_DB_NAME,
    TEST_DB_PORT,
    TEST_DB_USER,
    UnsafeTestDatabaseError,
)
from support.redis import TEST_REDIS_HOST, TEST_REDIS_PORT, UnsafeTestRedisError

TEST_REDIS_DB = 0

Kind = Literal["PostgreSQL", "Redis"]

_ALLOWED: dict[Kind, str] = {
    "PostgreSQL": (
        f"{TEST_DB_HOST}:{TEST_DB_PORT}, user {TEST_DB_USER!r}, "
        f"database {TEST_DB_NAME!r}"
    ),
    "Redis": f"{TEST_REDIS_HOST}:{TEST_REDIS_PORT}, db {TEST_REDIS_DB}",
}


class ConnectionGuardError(RuntimeError):
    """The guard cannot be installed, so no test may run."""


# --- Refusals: raised and remembered -----------------------------------------


@dataclass(frozen=True)
class Refusal:
    """One connection that was refused. Never holds a password."""

    kind: Kind
    # What was wrong: "host", "port", "user", "database", "db", ...
    part: str
    # The value found there, already made safe to print.
    found: str

    def __str__(self) -> str:
        return (
            f"Refused to open a {self.kind} connection from a test: {self.part} "
            f"is {self.found}. Tests may only use {_ALLOWED[self.kind]}."
        )


_unexpected: list[Refusal] = []


@dataclass(frozen=True)
class _Block:
    """An open ``expecting_refusals()`` block."""

    caught: list[Refusal]
    as_outage: bool


# The blocks that are open right now, innermost last. A plain list and not a
# ContextVar: a refusal may happen in a background task or a thread, and it
# belongs to the open block there too.
_expecting: list[_Block] = []


def refusals() -> tuple[Refusal, ...]:
    """The refusals no test has claimed so far."""
    return tuple(_unexpected)


def clear_refusals() -> None:
    _unexpected.clear()


def take_unexpected_refusals() -> tuple[Refusal, ...]:
    """Return the unclaimed refusals and forget them.

    For the fixture that runs around every test: anything returned here means
    the test tried to reach a service it must not reach.
    """
    taken = refusals()
    clear_refusals()
    return taken


@contextmanager
def expecting_refusals(*, as_outage: bool = False) -> Iterator[list[Refusal]]:
    """For a test that provokes a refusal on purpose.

    Refusals inside the block land in the list it yields, not among the
    unexpected ones. The block does not swallow the exception and does not
    insist on a refusal: the test asserts what it expects of the list.

    ``as_outage=True`` is for tests about a service that is DOWN. They point
    the app at a port nothing listens on and check how it copes. Such a target
    is refused like any other and no socket is opened, but the error is the
    one a dead service causes, because the app may react to its type.
    """
    block = _Block(caught=[], as_outage=as_outage)
    _expecting.append(block)
    try:
        yield block.caught
    finally:
        # By identity: two blocks with empty lists are equal, `remove` could
        # take the wrong one.
        _expecting[:] = [other for other in _expecting if other is not block]


# Host names, paths, user and database names. Anything else (an "@", a ":", a
# space) may be a connection string somebody passed in the wrong place, and
# such a string can contain a password.
_PRINTABLE = re.compile(r"[\w./\\~-]+")


def _shown(value: object) -> str:
    if value is None or isinstance(value, int):
        return repr(value)
    if isinstance(value, str) and (value == "" or _PRINTABLE.fullmatch(value)):
        return repr(value)
    return "a value not shown here, because it may contain a password"


def _refuse(kind: Kind, part: str, value: object) -> NoReturn:
    refusal = Refusal(kind=kind, part=part, found=_shown(value))
    block = _expecting[-1] if _expecting else None
    (block.caught if block else _unexpected).append(refusal)
    if block and block.as_outage:
        # What asyncpg passes on, and what redis-py turns it into.
        if kind == "PostgreSQL":
            raise ConnectionRefusedError(str(refusal))
        raise RedisConnectionError(str(refusal))
    if kind == "PostgreSQL":
        raise UnsafeTestDatabaseError(str(refusal))
    raise UnsafeTestRedisError(str(refusal))


# --- The checks ----------------------------------------------------------------


def _check_postgres(addr: Any, params: Any) -> None:
    """``addr`` and ``params`` are asyncpg's own, fully resolved values."""
    if isinstance(addr, str):
        _refuse("PostgreSQL", "unix socket", addr)
    host, port = addr
    found = [
        ("host", host, TEST_DB_HOST),
        ("port", port, TEST_DB_PORT),
        ("user", params.user, TEST_DB_USER),
        ("database", params.database, TEST_DB_NAME),
    ]
    # asyncpg sends `server_settings` after user and database in the same
    # message, and PostgreSQL uses the last value it reads. So these two names
    # would silently replace the values checked above.
    overrides = params.server_settings or {}
    found += [
        (f"server_settings[{name!r}]", overrides[name], wanted)
        for name, wanted in (("user", TEST_DB_USER), ("database", TEST_DB_NAME))
        if name in overrides
    ]
    for part, value, wanted in found:
        if value != wanted:
            _refuse("PostgreSQL", part, value)


def _check_redis(connection: Any) -> None:
    if hasattr(connection, "path"):
        _refuse("Redis", "unix socket", connection.path)
    if not (hasattr(connection, "host") and hasattr(connection, "port")):
        # Unknown kind of connection: nothing to compare, so no.
        _refuse("Redis", "connection class", type(connection).__name__)
    for part, value, wanted in (
        ("host", connection.host, TEST_REDIS_HOST),
        ("port", connection.port, TEST_REDIS_PORT),
        ("db", connection.db, TEST_REDIS_DB),
    ):
        if value != wanted:
            _refuse("Redis", part, value)


# --- The wrappers --------------------------------------------------------------


def _guard_asyncpg(original: Any) -> Any:
    # Keyword-only, like the original. If asyncpg ever passes these values
    # another way, this raises a TypeError instead of letting a call through.
    @functools.wraps(original)
    async def guarded(*, addr: Any, params: Any, **others: Any) -> Any:
        _check_postgres(addr, params)
        return await original(addr=addr, params=params, **others)

    return guarded


def _guard_redis_async(original: Any) -> Any:
    @functools.wraps(original)
    async def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        _check_redis(self)
        return await original(self, *args, **kwargs)

    return guarded


def _guard_redis_sync(original: Any) -> Any:
    @functools.wraps(original)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        _check_redis(self)
        return original(self, *args, **kwargs)

    return guarded


# --- The library functions the guard stands in front of --------------------------


@dataclass(frozen=True)
class Chokepoint:
    """A function in an installed library, named by where it lives."""

    module: str
    # The class it is a method of; None for a function of the module.
    owner: str | None
    name: str
    wrap: Callable[[Any], Any]
    # Parameters the wrapper reads.
    needs: tuple[str, ...] = ()

    def __str__(self) -> str:
        return ".".join(filter(None, (self.module, self.owner, self.name)))

    def place(self) -> Any:
        """The module or class that holds the function."""
        module = importlib.import_module(self.module)
        return getattr(module, self.owner) if self.owner else module


# All private library names the guard relies on are here and in _PG_PARAMS.
# Checked with asyncpg 0.32 and redis-py 5.3; if an upgrade moves one of them,
# install() stops the test run.
#
# asyncpg: `connect`, pools and SQLAlchemy all end in `_connect`, which works
# out the addresses from arguments, DSN, service file and PG* variables and
# then calls `_connect_addr` once per address.
#
# redis-py: `connect` is where the check belongs, because the asyncio client
# turns every exception from the inner `_connect` into a ConnectionError. The
# inner methods are guarded as well, for a subclass that brings its own
# `connect`. The TLS classes inherit from `Connection`, arq uses the asyncio
# client.
CHOKEPOINTS = (
    Chokepoint(
        "asyncpg.connect_utils",
        None,
        "_connect_addr",
        _guard_asyncpg,
        needs=("addr", "params"),
    ),
    *(
        Chokepoint(module, owner, name, wrap)
        for module, wrap in (
            ("redis.asyncio.connection", _guard_redis_async),
            ("redis.connection", _guard_redis_sync),
        )
        for owner, name in (
            ("AbstractConnection", "connect"),
            ("Connection", "_connect"),
            ("UnixDomainSocketConnection", "_connect"),
        )
    ),
)
# The fields of asyncpg's resolved parameters that `_check_postgres` reads.
_PG_PARAMS = ("asyncpg.connect_utils", "_ConnectionParameters")
_PG_PARAMS_FIELDS = frozenset({"user", "database", "server_settings"})


# --- Installing ------------------------------------------------------------------


@dataclass(frozen=True)
class _Replaced:
    """One library function that ``install()`` put a wrapper in front of."""

    # The module or class that holds the function.
    place: Any
    name: str
    original: Any
    wrapper: Any

    def in_place(self) -> bool:
        return vars(self.place).get(self.name) is self.wrapper


_replaced: list[_Replaced] = []


def _is_guarded(chokepoint: Chokepoint) -> bool:
    try:
        place = chokepoint.place()
    except (ImportError, AttributeError):
        return False
    return any(
        entry.place is place and entry.name == chokepoint.name and entry.in_place()
        for entry in _replaced
    )


def unguarded() -> tuple[Chokepoint, ...]:
    """The chokepoints that have no wrapper of this guard at this moment.

    Looks at the library functions themselves, not only at what ``install()``
    once did: a test can put an original function back or reload a driver
    module, and the guard is then off although it was installed.
    """
    return tuple(point for point in CHOKEPOINTS if not _is_guarded(point))


def is_installed() -> bool:
    """Whether every chokepoint is guarded right now."""
    return not unguarded()


def _missing(what: str) -> ConnectionGuardError:
    return ConnectionGuardError(
        f"The connection guard relies on {what}, which the installed library "
        "does not have (any more). Without it a test could reach a real "
        "database, so no test may run. Adapt tests/support/connection_guard.py."
    )


def _find(chokepoint: Chokepoint) -> tuple[Any, Any]:
    try:
        place = chokepoint.place()
        # vars() and not getattr(): the function must be defined right here.
        # If it were only inherited, the class that really defines it would
        # stay unguarded.
        original = vars(place)[chokepoint.name]
    except (ImportError, AttributeError, KeyError) as exc:
        raise _missing(str(chokepoint)) from exc
    parameters = inspect.signature(original).parameters
    for name in chokepoint.needs:
        if name not in parameters:
            raise _missing(f"the parameter {name!r} of {chokepoint}")
    return place, original


def _check_postgres_params() -> None:
    module, name = _PG_PARAMS
    params = getattr(importlib.import_module(module), name, None)
    if not set(getattr(params, "_fields", ())) >= _PG_PARAMS_FIELDS:
        raise _missing(f"the fields {sorted(_PG_PARAMS_FIELDS)} of {module}.{name}")


def install() -> None:
    """Guard this process. Calling it again closes gaps, or changes nothing.

    A gap is closed by wrapping the function that is there NOW. After a reload
    that is a new function, and the one remembered from before is out of date.
    """
    # Look everything up first, so a failure leaves nothing half guarded.
    found = [(point, *_find(point)) for point in unguarded()]
    _check_postgres_params()
    for point, place, original in found:
        wrapper = point.wrap(original)
        # Forget what used to be in this place. A class from before a reload
        # is another place: its entry stays, and so does its wrapper.
        _replaced[:] = [
            entry
            for entry in _replaced
            if not (entry.place is place and entry.name == point.name)
        ]
        setattr(place, point.name, wrapper)
        _replaced.append(_Replaced(place, point.name, original, wrapper))


def uninstall() -> None:
    """Put the original functions back. Only the guard's own tests need this."""
    while _replaced:
        entry = _replaced.pop()
        # If something else is there by now, it is not ours to overwrite.
        if entry.in_place():
            setattr(entry.place, entry.name, entry.original)
