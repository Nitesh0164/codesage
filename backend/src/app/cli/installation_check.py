"""Manual end-to-end check: ``uv run poe installation-check``.

Plays the life of ONE made-up installation through the real path

    signed request -> API -> PostgreSQL -> Redis -> worker -> PostgreSQL

and looks into the database after every step. It needs the API
(``uv run poe dev``), the worker (``uv run poe worker``) and a migrated
database (``uv run poe db-upgrade``).

Nothing comes from GitHub and nothing is sent to GitHub. The events are
built here, signed with the webhook secret from the settings and posted to
127.0.0.1. The records they create use fixed made-up ids (see
``app.services.synthetic``) and are deleted again at the end, also when a
step fails: the installation, its repositories, the review runs recorded for
them and the delivery records of these events. Leftovers of an interrupted
run are deleted at the start.

Two of the events are about pull requests. The made-up repositories have no
consent, so the worker records the first as skipped and reviews nothing.

The secret is used for signing only. Nothing secret is printed.
"""

import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr, ValidationError
from redis.asyncio import Redis
from sqlalchemy.exc import DBAPIError

from app.core.clock import utc_now
from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.redis_client import create_redis
from app.github.token_cache import InstallationTokenCache
from app.github.tokens import UNRESTRICTED, InstallationToken
from app.github.webhook_check import Answer, post, signed_headers
from app.models import DeliveryStatus, ReviewRunStatus
from app.repositories.installations import SyntheticCleanupRefusedError
from app.services.synthetic import (
    SYNTHETIC_ACCOUNT_ID,
    SYNTHETIC_ACCOUNT_LOGIN,
    SYNTHETIC_INSTALLATION_ID,
    SYNTHETIC_REPOSITORY_IDS,
    SYNTHETIC_UNKNOWN_REPOSITORY_ID,
    SyntheticRecords,
    SyntheticRun,
    SyntheticState,
)

REPO_A, REPO_B, REPO_C = SYNTHETIC_REPOSITORY_IDS
PULL_REQUEST_NUMBER = 1
NO_CONSENT = ReviewRunStatus.SKIPPED_NO_CONSENT.value
# What the pull request step leaves behind: one run, however often it is sent.
SKIPPED_RUN = SyntheticRun(REPO_B, PULL_REQUEST_NUMBER, NO_CONSENT)
WORKER_WAIT_SECONDS = 15.0
POLL_SECONDS = 0.1

Sender = Callable[[bytes, dict[str, str]], Awaitable[Answer]]
Output = Callable[[str], None]
# Looks at the database state and at "is the planted cache entry gone?".
# Returns what is wrong, or None.
Expectation = Callable[[SyntheticState | None, bool], str | None]


@dataclass(frozen=True)
class Step:
    description: str
    event: str
    payload: dict[str, Any]
    expect: Expectation
    # Put a placeholder entry into the token cache first; the step must
    # make it disappear.
    plant_cache_entry: bool = False
    # Send the same delivery a second time and expect "duplicate".
    send_twice: bool = False
    # The word the worker must leave on the delivery, if the step says one.
    result: str | None = None
    delivery_id: str = field(default_factory=lambda: str(uuid.uuid4()))


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


def _repository(repository_id: int) -> dict[str, Any]:
    number = SYNTHETIC_REPOSITORY_IDS.index(repository_id) + 1
    return {
        "id": repository_id,
        "full_name": f"{SYNTHETIC_ACCOUNT_LOGIN}/synthetic-{number}",
        "private": True,
    }


def _installation(updated_at: datetime) -> dict[str, Any]:
    return {
        "id": SYNTHETIC_INSTALLATION_ID,
        "account": {
            "id": SYNTHETIC_ACCOUNT_ID,
            "login": SYNTHETIC_ACCOUNT_LOGIN,
            "type": "User",
        },
        "repository_selection": "selected",
        "updated_at": updated_at.isoformat(),
    }


def _installation_event(
    action: str, updated_at: datetime, repositories: tuple[int, ...] = ()
) -> dict[str, Any]:
    return {
        "action": action,
        "installation": _installation(updated_at),
        "repositories": [_repository(r) for r in repositories],
    }


def _repositories_event(
    action: str, updated_at: datetime, repository_id: int
) -> dict[str, Any]:
    changed = [_repository(repository_id)]
    return {
        "action": action,
        "installation": _installation(updated_at),
        "repositories_added": changed if action == "added" else [],
        "repositories_removed": changed if action == "removed" else [],
    }


def _pull_request_event(repository_id: int) -> dict[str, Any]:
    # Here GitHub sends the installation's id without its account.
    return {
        "action": "opened",
        "number": PULL_REQUEST_NUMBER,
        "installation": {"id": SYNTHETIC_INSTALLATION_ID},
        "repository": {"id": repository_id},
    }


def _expect(
    *,
    active: set[int],
    removed: set[int] | None = None,
    suspended: bool = False,
    uninstalled: bool = False,
    cache_entry_gone: bool | None = None,
    runs: tuple[SyntheticRun, ...] | None = None,
) -> Expectation:
    def check(state: SyntheticState | None, gone: bool) -> str | None:
        if state is None:
            return "no installation row"
        if state.uninstalled != uninstalled:
            return f"uninstalled is {state.uninstalled}"
        if state.suspended != suspended:
            return f"suspended is {state.suspended}"
        if state.active_repository_ids() != active:
            return f"{len(state.active_repository_ids())} active repositories"
        if state.removed_repository_ids() != (removed or set()):
            return f"{len(state.removed_repository_ids())} removed repositories"
        if state.any_switch_on():
            return "a repository has reviews or the sandbox switched on"
        if cache_entry_gone is not None and gone != cache_entry_gone:
            return "the cached token entry was not dropped"
        if runs is not None and state.runs != runs:
            return f"{len(state.runs)} runs, or not the expected ones"
        return None

    return check


def build_steps(start: datetime) -> list[Step]:
    """The scenario. ``at(n)`` is GitHub's clock: n minutes after the start."""

    def at(minutes: int) -> datetime:
        return start + timedelta(minutes=minutes)

    return [
        Step(
            "install with two repositories; sent twice, stored once",
            "installation",
            _installation_event("created", at(1), (REPO_A, REPO_B)),
            _expect(active={REPO_A, REPO_B}),
            send_twice=True,
        ),
        Step(
            "repository added",
            "installation_repositories",
            _repositories_event("added", at(2), REPO_C),
            _expect(active={REPO_A, REPO_B, REPO_C}, cache_entry_gone=True),
            plant_cache_entry=True,
        ),
        Step(
            "repository removed",
            "installation_repositories",
            _repositories_event("removed", at(3), REPO_A),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}, cache_entry_gone=True),
            plant_cache_entry=True,
        ),
        Step(
            "late 'added' from before the removal does not restore it",
            "installation_repositories",
            _repositories_event("added", at(2), REPO_A),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}),
        ),
        Step(
            "pull request without consent; sent twice, one skipped run",
            "pull_request",
            _pull_request_event(REPO_B),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}, runs=(SKIPPED_RUN,)),
            send_twice=True,
            result=NO_CONSENT,
        ),
        Step(
            "pull request of a repository it does not have; no run",
            "pull_request",
            _pull_request_event(SYNTHETIC_UNKNOWN_REPOSITORY_ID),
            # Still only the run of the step before.
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}, runs=(SKIPPED_RUN,)),
            result=NO_CONSENT,
        ),
        Step(
            "suspend",
            "installation",
            _installation_event("suspend", at(4)),
            _expect(
                active={REPO_B, REPO_C},
                removed={REPO_A},
                suspended=True,
                cache_entry_gone=True,
            ),
            plant_cache_entry=True,
        ),
        Step(
            "late 'unsuspend' from before the suspension does not lift it",
            "installation",
            _installation_event("unsuspend", at(3)),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}, suspended=True),
        ),
        Step(
            "unsuspend",
            "installation",
            _installation_event("unsuspend", at(5)),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}),
        ),
        Step(
            "new permissions accepted",
            "installation",
            _installation_event("new_permissions_accepted", at(6)),
            _expect(active={REPO_B, REPO_C}, removed={REPO_A}, cache_entry_gone=True),
            plant_cache_entry=True,
        ),
        Step(
            "uninstall",
            "installation",
            _installation_event("deleted", at(7)),
            _expect(
                active=set(),
                removed={REPO_A, REPO_B, REPO_C},
                uninstalled=True,
                cache_entry_gone=True,
            ),
            plant_cache_entry=True,
        ),
        Step(
            "'created' after the uninstall does not bring it back",
            "installation",
            _installation_event("created", at(8), (REPO_A, REPO_B)),
            _expect(active=set(), removed={REPO_A, REPO_B, REPO_C}, uninstalled=True),
        ),
    ]


class InstallationCheck:
    def __init__(
        self,
        *,
        secret: bytes,
        send: Sender,
        records: SyntheticRecords,
        redis: Redis,
        out: Output = _print,
        worker_wait_seconds: float = WORKER_WAIT_SECONDS,
    ) -> None:
        self._secret = secret
        self._send = send
        self._records = records
        # Redis is used for one thing here: planting a placeholder entry in
        # the token cache, to see that an event removes it.
        self._cache = InstallationTokenCache(redis)
        self._out = out
        self._worker_wait_seconds = worker_wait_seconds

    async def run(self) -> int:
        """0 = all passed, 4 = a step failed, 6 = the worker did not answer."""
        leftovers = await self._records.remove()
        if any(leftovers):
            self._out("Removed the records of an earlier, interrupted run.")
        steps = build_steps(utc_now() - timedelta(hours=1))
        failures = 0
        try:
            for number, step in enumerate(steps, 1):
                problem = await self._run_step(step)
                failures += problem is not None
                verdict = "PASS" if problem is None else f"FAIL ({problem})"
                self._out(f"{number:>2}. {verdict}  {step.description}")
                if problem == _NO_WORKER:
                    self._out("Is the worker running? Start it: uv run poe worker")
                    return 6
        finally:
            await self._drop_cache_entry()
            removed = await self._records.remove()
            self._out(
                f"Cleanup: removed {removed[0]} installation, {removed[1]} "
                f"repositories and {removed[2]} delivery records "
                "(the synthetic ones only)."
            )
        if failures:
            self._out(f"{failures} of {len(steps)} checks failed.")
            return 4
        self._out(f"All {len(steps)} checks passed.")
        return 0

    async def _run_step(self, step: Step) -> str | None:
        if step.plant_cache_entry:
            await self._plant_cache_entry()
        body = json.dumps(step.payload).encode("utf-8")
        headers = signed_headers(self._secret, body, step.event, step.delivery_id)
        answer = await self._send(body, headers)
        if (answer.status_code, answer.status) != (202, "accepted"):
            return f"answer {answer.status_code} {answer.status}"
        problem = await self._job_problem(step.delivery_id)
        if problem is not None:
            return problem
        if step.send_twice:
            again = await self._send(body, headers)
            if (again.status_code, again.status) != (202, "duplicate"):
                return f"second answer {again.status_code} {again.status}"
        if step.result is not None:
            delivery = await self._records.delivery(step.delivery_id)
            if delivery is None or delivery.result != step.result:
                return f"result {delivery.result if delivery else None}"
        gone = await self._cache_entry_gone()
        return step.expect(await self._records.state(), gone)

    async def _job_problem(self, delivery_id: str) -> str | None:
        """Wait until the worker has processed the delivery.

        The delivery's row in PostgreSQL says so. None means "processed".
        """
        waited = 0.0
        while waited <= self._worker_wait_seconds:
            delivery = await self._records.delivery(delivery_id)
            if delivery is None:
                return "the delivery was not recorded"
            if delivery.status == DeliveryStatus.PROCESSED.value:
                return None
            if delivery.status == DeliveryStatus.DEAD.value:
                return f"the delivery was given up ({delivery.result})"
            await asyncio.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
        return _NO_WORKER

    async def _plant_cache_entry(self) -> None:
        now = utc_now()
        await self._cache.set(
            InstallationToken(
                installation_id=SYNTHETIC_INSTALLATION_ID,
                scope=UNRESTRICTED,
                # A placeholder, not a credential: GitHub never issued it.
                token=SecretStr("synthetic-placeholder-not-a-credential"),
                expires_at=now + timedelta(hours=1),
            ),
            now,
            await self._cache.epoch(SYNTHETIC_INSTALLATION_ID),
        )

    async def _cache_entry_gone(self) -> bool:
        cached = await self._cache.get(
            SYNTHETIC_INSTALLATION_ID, UNRESTRICTED, utc_now()
        )
        return cached is None

    async def _drop_cache_entry(self) -> None:
        await self._cache.delete_installation(SYNTHETIC_INSTALLATION_ID)


_NO_WORKER = "the job did not finish"


async def run(settings: Settings, out: Output = _print) -> int:
    if settings.github_webhook_secret is None:
        out("GITHUB_WEBHOOK_SECRET is not set in .env. Set it and restart the API.")
        return 2
    secret = settings.github_webhook_secret.get_secret_value().encode("utf-8")

    async def send(body: bytes, headers: dict[str, str]) -> Answer:
        # http.client blocks; run it beside the event loop.
        return await asyncio.to_thread(post, settings, body, headers)

    engine = create_engine(settings)
    redis = create_redis(settings)
    try:
        check = InstallationCheck(
            secret=secret,
            send=send,
            records=SyntheticRecords(create_session_factory(engine)),
            redis=redis,
            out=out,
        )
        return await _guarded(check, settings, out)
    finally:
        await redis.aclose()
        await engine.dispose()


async def _guarded(check: InstallationCheck, settings: Settings, out: Output) -> int:
    """Run the check and turn the expected failures into plain messages."""
    problem: str | None = None
    try:
        return await check.run()
    except SyntheticCleanupRefusedError:
        out("Cleanup refused: the synthetic installation has repositories that")
        out("this check did not create. Nothing was deleted.")
        return 7
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    out(f"The check could not run ({problem}). It needs:")
    out("  uv run poe up           PostgreSQL and Redis")
    out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
    out(f"  uv run poe dev          the API on port {settings.api_port}")
    out("  uv run poe worker       the worker")
    return 3


def main() -> None:
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        raise SystemExit(1) from None
    raise SystemExit(asyncio.run(run(settings)))


if __name__ == "__main__":
    main()
