"""The records of the manual installation check, and how to remove them.

``uv run poe installation-check`` sends synthetic webhook events for ONE
made-up installation. Its ids are fixed and far above anything GitHub hands
out (GitHub's ids are around ten digits, these have nineteen), so they can
never collide with a real installation, account or repository.

The cleanup deletes exactly these records: the installation must match in
its GitHub id, its account id and its account name, and only the listed
repository ids are deleted with it. Of the delivery records, only those
that name the synthetic installation are deleted.
"""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.context import SystemContext
from app.repositories.installations import (
    delete_synthetic_records,
    get_installation,
    list_repositories,
)
from app.repositories.webhook_deliveries import (
    delete_installation_deliveries,
    get_delivery,
)

SYNTHETIC_INSTALLATION_ID = 9_000_000_000_000_000_001
SYNTHETIC_ACCOUNT_ID = 9_000_000_000_000_000_002
SYNTHETIC_ACCOUNT_LOGIN = "codesage-synthetic"
SYNTHETIC_REPOSITORY_IDS = (
    9_000_000_000_000_000_011,
    9_000_000_000_000_000_012,
    9_000_000_000_000_000_013,
)

CHECK = SystemContext("synthetic_installation_check")


@dataclass(frozen=True)
class SyntheticRepository:
    github_repository_id: int
    removed: bool
    reviews_enabled: bool
    sandbox_approved: bool


@dataclass(frozen=True)
class SyntheticDelivery:
    status: str
    result: str | None
    attempts: int


@dataclass(frozen=True)
class SyntheticState:
    suspended: bool
    uninstalled: bool
    repositories: tuple[SyntheticRepository, ...]

    def active_repository_ids(self) -> set[int]:
        return {r.github_repository_id for r in self.repositories if not r.removed}

    def removed_repository_ids(self) -> set[int]:
        return {r.github_repository_id for r in self.repositories if r.removed}

    def any_switch_on(self) -> bool:
        return any(r.reviews_enabled or r.sandbox_approved for r in self.repositories)


class SyntheticRecords:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def state(self) -> SyntheticState | None:
        """What the database holds about the synthetic installation."""
        async with self._sessions() as session:
            row = await get_installation(session, CHECK, SYNTHETIC_INSTALLATION_ID)
            if row is None:
                return None
            repositories = await list_repositories(session, CHECK, row)
            return SyntheticState(
                suspended=row.suspended_at is not None,
                uninstalled=row.uninstalled_at is not None,
                repositories=tuple(
                    SyntheticRepository(
                        github_repository_id=r.github_repository_id,
                        removed=r.removed_at is not None,
                        reviews_enabled=r.reviews_enabled,
                        sandbox_approved=r.sandbox_approved,
                    )
                    for r in repositories
                ),
            )

    async def delivery(self, delivery_id: str) -> SyntheticDelivery | None:
        """Where one delivery stands, or None if no row has this id."""
        async with self._sessions() as session:
            row = await get_delivery(session, CHECK, delivery_id)
            if row is None:
                return None
            return SyntheticDelivery(
                status=row.status, result=row.result, attempts=row.attempts
            )

    async def remove(self) -> tuple[int, int, int]:
        """Delete the synthetic records.

        Returns (installations, repositories, delivery records). The
        delivery records go first: a delivery that is still waiting would
        otherwise be processed later and create the installation again.
        """
        async with self._sessions() as session, session.begin():
            deliveries = await delete_installation_deliveries(
                session, CHECK, github_installation_id=SYNTHETIC_INSTALLATION_ID
            )
            installations, repositories = await delete_synthetic_records(
                session,
                CHECK,
                github_installation_id=SYNTHETIC_INSTALLATION_ID,
                account_id=SYNTHETIC_ACCOUNT_ID,
                account_login=SYNTHETIC_ACCOUNT_LOGIN,
                github_repository_ids=SYNTHETIC_REPOSITORY_IDS,
            )
            return installations, repositories, deliveries
