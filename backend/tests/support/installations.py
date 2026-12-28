"""Helpers for installation tests: synthetic payloads, envelopes, fakes."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.github.token_cache import InstallationTokenCache
from app.github.webhook_events import WebhookEnvelope
from app.models import Installation, Repository
from app.services.installations import InstallationSyncService, SyncResult

SessionFactory = async_sessionmaker[AsyncSession]

INSTALLATION_ID = 4242
OTHER_INSTALLATION_ID = 5151
ACCOUNT_ID = 9001
REPO_A, REPO_B, REPO_C = 701, 702, 703

# Strings that exist only inside test payloads. If one shows up in a log
# line, a name leaked that the logs must not contain.
LOGIN_MARKER = "ACCOUNT-NAME-MUST-NOT-LEAK-51c2"
REPO_NAME_MARKER = "REPO-NAME-MUST-NOT-LEAK-9d07"

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    """A point on the test clock: ``minutes`` after T0."""
    return T0 + timedelta(minutes=minutes)


def repo(repository_id: int, *, private: bool = True) -> dict[str, Any]:
    return {
        "id": repository_id,
        "full_name": f"{REPO_NAME_MARKER}/{repository_id}",
        "private": private,
    }


def installation_object(
    updated_at: datetime,
    *,
    installation_id: int = INSTALLATION_ID,
    login: str = LOGIN_MARKER,
    selection: str = "selected",
    suspended_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": installation_id,
        "account": {"id": ACCOUNT_ID, "login": login, "type": "User"},
        "repository_selection": selection,
        "updated_at": updated_at.isoformat(),
        "suspended_at": suspended_at.isoformat() if suspended_at else None,
        "permissions": {"contents": "read"},
    }


def installation_payload(
    action: str,
    updated_at: datetime,
    repositories: tuple[int, ...] = (),
    **installation: Any,
) -> dict[str, Any]:
    return {
        "action": action,
        "installation": installation_object(updated_at, **installation),
        "repositories": [repo(r) for r in repositories],
    }


def repositories_payload(
    action: str,
    updated_at: datetime,
    *repository_ids: int,
    **installation: Any,
) -> dict[str, Any]:
    changed = [repo(r) for r in repository_ids]
    return {
        "action": action,
        "installation": installation_object(updated_at, **installation),
        "repositories_added": changed if action == "added" else [],
        "repositories_removed": changed if action == "removed" else [],
    }


_deliveries = 0


def envelope(
    event: str,
    action: str | None,
    received_at: datetime,
    *,
    installation_id: int = INSTALLATION_ID,
    delivery_id: str | None = None,
) -> WebhookEnvelope:
    global _deliveries
    _deliveries += 1
    return WebhookEnvelope(
        delivery_id=delivery_id or f"delivery-{_deliveries:08d}",
        event=event,
        action=action,
        installation_id=installation_id,
        received_at=received_at,
    )


class RecordingTokenCache(InstallationTokenCache):
    """Stands in for the Redis cache and remembers what was dropped."""

    def __init__(self) -> None:
        self.dropped: list[int] = []
        self.fail = False

    async def delete_installation(self, installation_id: int) -> int:
        if self.fail:
            raise ConnectionError("redis is down")
        self.dropped.append(installation_id)
        return 1


class TransactionalSync:
    """Runs each event the way the worker does: in ONE transaction.

    The service itself works inside a transaction it is given; in
    production ``WebhookProcessor`` opens and commits it. These rule tests
    do not need deliveries, so this small stand-in opens it instead.
    """

    def __init__(
        self,
        sessions: SessionFactory,
        tokens: InstallationTokenCache,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = sessions
        self.service = InstallationSyncService(tokens, clock=clock)

    async def on_installation(
        self, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        async with self._sessions() as session, session.begin():
            return await self.service.on_installation(session, envelope, payload)

    async def on_installation_repositories(
        self, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        async with self._sessions() as session, session.begin():
            return await self.service.on_installation_repositories(
                session, envelope, payload
            )

    async def on_authorization(
        self, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        async with self._sessions() as session, session.begin():
            return await self.service.on_authorization(session, envelope, payload)


async def installation_row(
    sessions: SessionFactory, installation_id: int = INSTALLATION_ID
) -> Installation | None:
    async with sessions() as session:
        return (
            await session.execute(
                select(Installation).where(
                    Installation.github_installation_id == installation_id
                )
            )
        ).scalar_one_or_none()


async def repository_rows(sessions: SessionFactory) -> dict[int, Repository]:
    """Every repository row, keyed by GitHub's repository id."""
    async with sessions() as session:
        rows = (await session.execute(select(Repository))).scalars()
        return {row.github_repository_id: row for row in rows}


async def snapshot(sessions: SessionFactory) -> list[tuple[Any, ...]]:
    """Every column of both tables, to prove that nothing changed."""
    async with sessions() as session:
        installations = await session.execute(
            text("SELECT * FROM installations ORDER BY id")
        )
        repositories = await session.execute(
            text("SELECT * FROM repositories ORDER BY id")
        )
        return [tuple(r) for r in installations] + [tuple(r) for r in repositories]


# Whoever "switched on" in ``switch_on``. Nobody signs in as them.
SWITCHER_GITHUB_ID = 777001


async def switch_on(sessions: SessionFactory, repository_id: int) -> None:
    """What people do: an administrator consents and switches the reviews
    on, and an operator approves the sandbox. Written straight into the
    tables here; the database insists on the consent before the switch."""
    async with sessions() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO users (github_user_id, github_login, last_login_at) "
                "VALUES (:github_id, 'switch-on-login-marker', now()) "
                "ON CONFLICT (github_user_id) DO NOTHING"
            ),
            {"github_id": SWITCHER_GITHUB_ID},
        )
        await session.execute(
            text(
                "INSERT INTO repo_consents (repository_id, installation_id, "
                "granted_by_user_id, granted_by_github_user_id, "
                "consent_text_version, granted_at) "
                "SELECT r.id, r.installation_id, u.id, u.github_user_id, 'v1', "
                "r.created_at FROM repositories r, users u "
                "WHERE r.github_repository_id = :id AND u.github_user_id = :github_id"
            ),
            {"id": repository_id, "github_id": SWITCHER_GITHUB_ID},
        )
        await session.execute(
            text(
                "UPDATE repositories SET reviews_enabled = true, "
                "sandbox_approved = true WHERE github_repository_id = :id"
            ),
            {"id": repository_id},
        )
