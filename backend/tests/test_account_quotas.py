"""How many reviews an account may have: stored, not enforced yet."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AccountQuota
from app.repositories import account_quotas
from app.repositories.context import SystemContext, UserContext
from support.accounts import SessionFactory
from support.budget import ACCOUNT

TEST = SystemContext("account_quota_tests")


@pytest.fixture
def session(db_schema: None, db_session: AsyncSession) -> AsyncSession:
    return db_session


async def _set(
    session: AsyncSession, day: int, month: int, account: int = ACCOUNT
) -> AccountQuota:
    return await account_quotas.set_quota(
        session, TEST, account, reviews_per_day=day, reviews_per_month=month
    )


async def test_nothing_set_is_none(session: AsyncSession) -> None:
    await _set(session, 1, 2, account=ACCOUNT + 1)

    assert await account_quotas.quota_for(session, TEST, ACCOUNT) is None


async def test_a_quota_is_created_and_replaced(session: AsyncSession) -> None:
    created = await _set(session, 3, 40)
    assert (created.reviews_per_day, created.reviews_per_month) == (3, 40)
    await _set(session, 7, 70, account=ACCOUNT + 1)
    # now() stands still within the transaction of this test.
    await session.execute(
        text(
            "UPDATE account_quotas SET created_at = now() - interval '2 days', "
            "updated_at = now() - interval '1 day'"
        )
    )
    before = await account_quotas.quota_for(session, TEST, ACCOUNT)
    assert before is not None
    old_created, old_updated = before.created_at, before.updated_at

    replaced = await _set(session, 0, 0)

    assert (replaced.reviews_per_day, replaced.reviews_per_month) == (0, 0)
    assert replaced.created_at == old_created
    assert replaced.updated_at - old_updated == timedelta(days=1)
    rows = await session.execute(
        text(
            "SELECT github_account_id, reviews_per_day, reviews_per_month "
            "FROM account_quotas ORDER BY 1"
        )
    )
    assert [tuple(row) for row in rows] == [(ACCOUNT, 0, 0), (ACCOUNT + 1, 7, 70)]


async def test_a_quota_is_read_as_it_is_now(session: AsyncSession) -> None:
    await _set(session, 3, 40)
    await session.execute(text("UPDATE account_quotas SET reviews_per_day = 1"))

    quota = await account_quotas.quota_for(session, TEST, ACCOUNT)

    assert quota is not None and quota.reviews_per_day == 1


@pytest.mark.parametrize(("day", "month"), [(-1, 5), (-1, -1), (6, 5), (1, 0)])
async def test_the_database_refuses_impossible_numbers(
    session: AsyncSession, day: int, month: int
) -> None:
    with pytest.raises(IntegrityError, match="reviews_usable"):
        await _set(session, day, month)


async def test_a_day_may_have_the_whole_month(session: AsyncSession) -> None:
    assert (await _set(session, 5, 5)).reviews_per_day == 5


@pytest.mark.parametrize("account", [0, -1])
async def test_the_database_refuses_what_is_no_account(
    session: AsyncSession, account: int
) -> None:
    with pytest.raises(IntegrityError, match="github_account_id_positive"):
        await session.execute(
            text("INSERT INTO account_quotas VALUES (:account, 1, 1)"),
            {"account": account},
        )


@pytest.mark.parametrize("account", [0, -1, True, "7001", None])
async def test_only_an_account_id_is_accepted(account: Any) -> None:
    session: Any = None
    with pytest.raises(ValueError, match="not a GitHub account id"):
        await account_quotas.quota_for(session, TEST, account)
    with pytest.raises(ValueError, match="not a GitHub account id"):
        await _set(session, 1, 1, account=account)


class _Pretender(SystemContext):
    pass


@pytest.mark.parametrize(
    "ctx",
    [None, "system", UserContext(1), _Pretender("x")],
    ids=["nothing", "text", "user", "subclass"],
)
async def test_only_the_system_reads_and_writes_quotas(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await account_quotas.quota_for(session, ctx, ACCOUNT)
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await account_quotas.set_quota(
            session, ctx, ACCOUNT, reviews_per_day=1, reviews_per_month=1
        )


async def test_the_caller_commits(committing_sessions: SessionFactory) -> None:
    async with committing_sessions() as session:
        await _set(session, 1, 1)
        await session.rollback()
        assert await account_quotas.quota_for(session, TEST, ACCOUNT) is None
