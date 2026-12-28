"""What an administrator may read across ALL accounts.

The one place where a query is not limited to a user's own access. Every
function needs an ``AdminContext``.

The columns are named one by one, and only from ``repositories`` and
``installations``. This module does not import the tables that hold
tokens or sessions, so no query here can return one.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Installation, Repository
from app.repositories.context import AdminContext, require_admin
from app.repositories.reviews import reviews_allowed

MAX_PAGE_SIZE = 100
# One more than a page: the extra row answers "is there a next page?".
MAX_ROWS = MAX_PAGE_SIZE + 1


@dataclass(frozen=True)
class AdminRepository:
    repository_id: int
    github_repository_id: int
    full_name: str
    private: bool
    reviews_enabled: bool
    sandbox_approved: bool
    removed: bool
    installation_id: int
    account_login: str
    installation_suspended: bool
    installation_uninstalled: bool


async def list_all_repositories(
    session: AsyncSession,
    ctx: AdminContext,
    *,
    limit: int,
    after_id: int | None = None,
    current_version: str | None = None,
) -> list[AdminRepository]:
    """Every repository CodeSage knows, removed ones included, by id."""
    require_admin(ctx)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
    statement = select(
        Repository.id,
        Repository.github_repository_id,
        Repository.full_name,
        Repository.private,
        # Whether reviews may run (the one gate), not the stored switch.
        reviews_allowed(current_version).label("reviews_enabled"),
        Repository.sandbox_approved,
        Repository.removed_at,
        Repository.installation_id,
        Installation.account_login,
        Installation.suspended_at,
        Installation.uninstalled_at,
    ).join(Installation, Installation.id == Repository.installation_id)
    if after_id is not None:
        statement = statement.where(Repository.id > after_id)
    rows = await session.execute(statement.order_by(Repository.id).limit(limit))
    return [
        AdminRepository(
            repository_id=row.id,
            github_repository_id=row.github_repository_id,
            full_name=row.full_name,
            private=row.private,
            reviews_enabled=row.reviews_enabled,
            sandbox_approved=row.sandbox_approved,
            removed=row.removed_at is not None,
            installation_id=row.installation_id,
            account_login=row.account_login,
            installation_suspended=row.suspended_at is not None,
            installation_uninstalled=row.uninstalled_at is not None,
        )
        for row in rows
    ]
