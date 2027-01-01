"""Look at and exercise the access sync: ``uv run poe access-check``.

Without an option it changes nothing and prints, for the newest users, the
state of their stored GitHub tokens and of their access sync: ids, times
and counts. Never a token, a name of a person, or a repository name.

Options (each one is a deliberate action on the development setup):

``--sync USER_ID``
    Run one access sync for that user now, in this process. It asks the
    REAL GitHub with the user's stored token.

``--refresh USER_ID``
    Swap that user's refresh token for a new pair at the REAL GitHub now,
    whether or not the access token is about to expire.

``--revoke-event GITHUB_USER_ID``
    Send a signed synthetic ``github_app_authorization`` (revoked) event to
    the local API, as GitHub would after the user revoked the App. Nothing
    is revoked at GitHub. Needs ``poe dev`` and ``poe worker`` running.

``--record-installations USER_ID``
    Development aid. With webhook delivery switched off, CodeSage never
    learns that the App was installed anywhere, so a sync finds no known
    installation. This asks the REAL GitHub (with the user's token) for
    the user's installations and their repositories and sends each one to
    the local API as the signed ``installation`` (created) event GitHub
    itself would have delivered. Only on a loopback address. It records
    only the repositories that user can see. Needs ``poe dev`` and
    ``poe worker`` running.
"""

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.github.errors import GitHubAppError
from app.github.user_api import RequestBudget
from app.github.webhook_check import Answer, post, signed_headers
from app.models import PERMISSION_LEVELS
from app.services.access_sync import (
    MAX_REQUESTS_PER_SYNC,
    MAX_SECONDS_PER_SYNC,
    AccessSyncService,
    UserAccessOverview,
    build_access_sync,
)
from app.services.user_tokens import NoUsableTokenError

Output = Callable[[str], None]
Sender = Callable[[bytes, dict[str, str]], Awaitable[Answer]]

MAX_ID = 2**63 - 1


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


def _span(delta: timedelta) -> str:
    """A duration in words: '7 h 41 min', '3 min', 'under a minute'."""
    minutes = int(abs(delta).total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [
        f"{days} d" if days else "",
        f"{hours} h" if hours else "",
        f"{minutes} min" if minutes and not days else "",
    ]
    return " ".join(part for part in parts if part)


def _tokens_line(item: UserAccessOverview) -> str:
    row, now = item.row, item.now
    if not row.has_stored_grant:
        return "none (the user has to sign in again)"
    expires = row.grant_expires_at
    if expires is None:
        validity = "access token does not expire"
    elif expires <= now:
        validity = f"access token expired {_span(now - expires)} ago"
    else:
        validity = f"access token valid for {_span(expires - now)}"
    return f"yes, {validity}, {'renewable' if row.renewable else 'not renewable'}"


def _sync_line(item: UserAccessOverview, max_age: timedelta) -> str:
    synced, now = item.row.access_synced_at, item.now
    if synced is None:
        return "never (no access until the first sync)"
    age = now - synced
    limit = _span(max_age)
    if age >= max_age:
        return f"{_span(age)} ago: TOO OLD, counts for nothing (limit {limit})"
    return f"{_span(age)} ago (counts; limit {limit})"


def _waiting_line(item: UserAccessOverview) -> str:
    row, now = item.row, item.now
    requested, synced = row.access_sync_requested_at, row.access_synced_at
    waiting = requested is not None and (synced is None or synced < requested)
    text = "a sync is requested" if waiting else "nothing requested"
    retry = row.access_sync_retry_at
    if retry is not None and retry > now:
        text += f"; after a failure, not before {_span(retry - now)} from now"
    return text


def _visible_line(item: UserAccessOverview) -> str:
    total = sum(item.visible.values())
    if not total:
        return "0"
    # Strongest first.
    parts = [
        f"{level} {item.visible[level]}"
        for level in reversed(PERMISSION_LEVELS)
        if item.visible.get(level)
    ]
    return f"{total} ({', '.join(parts)})"


def render(
    items: Sequence[UserAccessOverview], max_age: timedelta, out: Output
) -> None:
    if not items:
        out("No user has signed in yet.")
        return
    out(f"Users shown: {len(items)} (newest sign-in first)")
    for item in items:
        row = item.row
        out("")
        out(f"user {row.user_id} (GitHub id {row.github_user_id})")
        out(f"  stored GitHub tokens:   {_tokens_line(item)}")
        out(f"  signed-in browsers:     {row.signed_in_browsers}")
        out(f"  last complete sync:     {_sync_line(item, max_age)}")
        out(f"  waiting:                {_waiting_line(item)}")
        out(f"  repositories visible:   {_visible_line(item)}")


async def _show(service: AccessSyncService, out: Output) -> int:
    render(await service.overview(), service.max_age, out)
    return 0


async def _sync(service: AccessSyncService, user_id: int, out: Output) -> int:
    outcome = await service.sync_user(user_id)
    out(f"Sync of user {user_id}: {outcome.value}")
    out("")
    return await _show(service, out)


async def _refresh(service: AccessSyncService, user_id: int, out: Output) -> int:
    problem: str | None = None
    refreshed = False
    try:
        token = await service.tokens.access_token_for(user_id, force_refresh=True)
        refreshed = token.refreshed
    except NoUsableTokenError as exc:
        problem = f"no usable token ({exc.reason.value})"
    except GitHubAppError as exc:
        # Our own errors: their text is written by us and holds no token.
        problem = str(exc)
    if problem is not None:
        out(f"Refresh of user {user_id} failed: {problem}")
        return 4
    if refreshed:
        out(f"Refresh of user {user_id}: GitHub issued a new pair; it is stored.")
    else:
        # No refresh token is stored (the App issues tokens that do not
        # expire), so GitHub was not asked.
        out(f"Refresh of user {user_id}: nothing to renew with; GitHub was not")
        out("asked. The stored access token is still the one in use.")
    out("")
    return await _show(service, out)


def _secret(settings: Settings, out: Output) -> bytes | None:
    if settings.github_webhook_secret is None:
        out("GITHUB_WEBHOOK_SECRET is not set in .env. Set it and restart the API.")
        return None
    return settings.github_webhook_secret.get_secret_value().encode("utf-8")


async def _deliver(
    send: Sender, secret: bytes, event: str, payload: dict[str, object], out: Output
) -> bool:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    delivery_id = str(uuid.uuid4())
    answer = await send(body, signed_headers(secret, body, event, delivery_id))
    out(f"  delivery {delivery_id}: HTTP {answer.status_code} {answer.status or ''}")
    return answer.status_code == 202


async def _revoke_event(
    settings: Settings, github_user_id: int, send: Sender, out: Output
) -> int:
    secret = _secret(settings, out)
    if secret is None:
        return 2
    out(f"Synthetic 'authorization revoked' event for GitHub id {github_user_id}:")
    accepted = await _deliver(
        send,
        secret,
        "github_app_authorization",
        {"action": "revoked", "sender": {"id": github_user_id}},
        out,
    )
    if not accepted:
        out("The API did not accept it. Is `uv run poe dev` running?")
        return 5
    out("Accepted. The worker now deletes that user's stored tokens and access")
    out("rows and ends their logins. Run `uv run poe access-check` to see it.")
    out("Nothing was revoked at GitHub: signing in again works as before.")
    return 0


async def _record_installations(
    settings: Settings,
    service: AccessSyncService,
    user_id: int,
    send: Sender,
    out: Output,
) -> int:
    if not settings.sign_in_allowed_here:
        out("Refused: this command only runs against a local development setup.")
        return 2
    secret = _secret(settings, out)
    if secret is None:
        return 2
    problem: str | None = None
    sent = failed = 0
    try:
        token = (await service.tokens.access_token_for(user_id)).token
        budget = RequestBudget(MAX_REQUESTS_PER_SYNC, MAX_SECONDS_PER_SYNC)
        found = await service.github.describe_installations(token, budget)
        out(f"GitHub lists {len(found)} installation(s) for user {user_id}.")
        for installation in found:
            if installation.suspended_at is not None:
                out(f"installation {installation.id}: suspended, skipped")
                continue
            repositories = await service.github.describe_installation_repositories(
                token, installation.id, budget
            )
            # Ids and counts on the screen; names only inside the event.
            out(f"installation {installation.id}: {len(repositories)} repositories")
            payload: dict[str, object] = {
                "action": "created",
                "installation": installation.model_dump(mode="json"),
                "repositories": [r.model_dump(mode="json") for r in repositories],
            }
            if await _deliver(send, secret, "installation", payload, out):
                sent += 1
            else:
                failed += 1
    except NoUsableTokenError as exc:
        problem = f"no usable token ({exc.reason.value})"
    except GitHubAppError as exc:
        problem = str(exc)
    if problem is not None:
        out(f"Could not ask GitHub: {problem}")
        return 4
    if failed:
        out("The API did not accept every event. Is `uv run poe dev` running?")
        return 5
    out(f"Sent {sent} event(s). When the worker has processed them, run:")
    out(f"  uv run poe access-check --sync {user_id}")
    return 0


def _id(text: str) -> int:
    value = int(text)
    if not 0 < value <= MAX_ID:
        raise argparse.ArgumentTypeError("must be a positive id")
    return value


def parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="access-check",
        description="Show or exercise the access sync. Prints ids and counts only.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--sync", type=_id, metavar="USER_ID")
    action.add_argument("--refresh", type=_id, metavar="USER_ID")
    action.add_argument("--revoke-event", type=_id, metavar="GITHUB_USER_ID")
    action.add_argument("--record-installations", type=_id, metavar="USER_ID")
    return parser.parse_args(list(argv))


async def run(
    settings: Settings,
    argv: Sequence[str] = (),
    out: Output = _print,
    send: Sender | None = None,
) -> int:
    options = parse(argv)

    async def post_to_local_api(body: bytes, headers: dict[str, str]) -> Answer:
        # http.client blocks; run it beside the event loop.
        return await asyncio.to_thread(post, settings, body, headers)

    send = send or post_to_local_api
    if options.revoke_event is not None:
        # Needs neither the database nor GitHub.
        return await _revoke_event(settings, options.revoke_event, send, out)

    engine = create_engine(settings)
    try:
        # One command asks once: nothing to remember.
        service = build_access_sync(
            settings, create_session_factory(engine), limits=None
        )
        if service is None:
            out("Sign-in is not configured (client id, client secret and")
            out("TOKEN_ENCRYPTION_KEYS are needed): there is nothing to sync.")
            return 2
        return await _guarded(options, settings, service, send, out)
    finally:
        await engine.dispose()


async def _guarded(
    options: argparse.Namespace,
    settings: Settings,
    service: AccessSyncService,
    send: Sender,
    out: Output,
) -> int:
    """Run the chosen action; turn expected failures into plain messages."""
    problem: str | None = None
    try:
        if options.sync is not None:
            return await _sync(service, options.sync, out)
        if options.refresh is not None:
            return await _refresh(service, options.refresh, out)
        if options.record_installations is not None:
            return await _record_installations(
                settings, service, options.record_installations, send, out
            )
        return await _show(service, out)
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    out(f"The command could not run ({problem}). It needs:")
    out("  uv run poe up           PostgreSQL and Redis")
    out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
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
    # Through our own log set-up, so the filter that blanks secrets applies
    # to whatever the services log while the command runs.
    configure_logging(settings.log_level, settings.log_format)
    raise SystemExit(asyncio.run(run(settings, sys.argv[1:])))


if __name__ == "__main__":
    main()
