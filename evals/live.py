"""The evaluation with the real model. It costs money, and only the owner starts it.

There is no way around anything in here. Each question goes through ``LlmClient``, built
as the review worker builds it: the two switches, the consent of the repository, the
state of the run, the limits of the run, the three budgets, the usage ledger. What the
client refuses is not asked.

So every case needs a review run of its own in the database, of a repository with an
active consent, and still open. They are listed in a file:

    {"low/sql-search": {"repository_id": 1, "run_id": 42}, ...}

This program does not make them: a run is made for the event of a pull request and
stands for the consent of somebody. It only refuses to begin if one is missing.
"""

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ReasoningEffort, Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.jobs.budget import store_before_the_end
from app.llm.client import LlmClient
from app.llm.openai_provider import OpenAIProvider, build_live_provider
from app.models import BudgetReservation, UsageEntry
from app.models.usage_ledger import LlmProvider
from app.repositories.app_settings import read_switches
from app.repositories.budgets import BudgetLimits
from app.repositories.context import SystemContext
from app.services.budget import UnsavedAnswers
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from app.services.consents import ConsentService
from cases import Arm, Case, EvalError, Line

EVALS = SystemContext("evals")


@dataclass(frozen=True)
class Live:
    settings: Settings
    clients: Mapping[ReasoningEffort | None, LlmClient]
    runs: Mapping[str, Mapping[str, int]]
    sessions: async_sessionmaker[AsyncSession]

    @asynccontextmanager
    async def open(self, arm: Arm, case: Case) -> AsyncIterator[Line]:
        run = self.runs[f"{arm.name}/{case.id}"]
        ask = self.clients[arm.effort].ask
        line = Line(ask, run["repository_id"], run["run_id"])
        yield line
        line.cost_usd = await _cost(self.sessions, line.run_id)


def check_runs(
    runs: Mapping[str, Mapping[str, int]], arms: Sequence[Arm], cases: Sequence[str]
) -> None:
    """Before the first question: half an evaluation costs money as well."""
    wanted = [f"{arm.name}/{case}" for arm in arms for case in cases]
    missing = [name for name in wanted if name not in runs]
    if missing:
        raise EvalError(f"no review run for {missing[0]} ({len(missing)} are missing)")
    if len({runs[name]["run_id"] for name in wanted}) != len(wanted):
        # Two cases would share the limits of one run, and their costs.
        raise EvalError("each case needs a review run of its own")


def check_switches(settings: Settings, *, ai_enabled: bool) -> None:
    """The client asks again for every question. This one only says it earlier."""
    if settings.openai_live is not True or ai_enabled is not True:
        raise EvalError("real calls are off (OPENAI_LIVE and ai_enabled)")


@asynccontextmanager
async def open_live(
    runs: Mapping[str, Mapping[str, int]], arms: Sequence[Arm], cases: Sequence[str]
) -> AsyncIterator[Live]:
    check_runs(runs, arms, cases)
    settings = get_settings()
    # First the switch that needs no database.
    check_switches(settings, ai_enabled=True)
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    unsaved = UnsavedAnswers()
    settler = BudgetSettler(sessions, unsaved=unsaved)
    provider = build_live_provider(settings)
    try:
        async with sessions() as session:
            switches = await read_switches(session, EVALS)
        check_switches(settings, ai_enabled=switches.ai_enabled)
        gate = BudgetGate(
            sessions,
            limits=BudgetLimits(
                global_day=settings.budget_global_daily_usd,
                global_month=settings.budget_global_monthly_usd,
                account_month=settings.budget_account_monthly_usd,
            ),
            unsaved=unsaved,
        )
        version = ConsentService(
            text_version=settings.consent_text_version
        ).current_version
        clients = {
            arm.effort: LlmClient(
                sessions,
                settings.model_copy(update={"llm_reasoning_effort_review": arm.effort}),
                gate=gate,
                settler=settler,
                text_version=version,
                live_provider=provider,
            )
            for arm in arms
        }
        yield Live(settings, clients, runs, sessions)
    finally:
        # An answer that is paid for but not stored would be gone with this program.
        await store_before_the_end(settler, unsaved)
        if isinstance(provider, OpenAIProvider):
            await provider.aclose()
        await engine.dispose()


async def _cost(
    sessions: async_sessionmaker[AsyncSession], run_id: int
) -> Decimal | None:
    """From the books: the ledger has the calls, the reservations the money. None: one
    of them is not closed yet, or nothing was asked."""
    async with sessions() as session:
        found = await session.execute(
            select(
                func.count(UsageEntry.id),
                func.count(BudgetReservation.charged_usd),
                func.sum(BudgetReservation.charged_usd),
            )
            .join(BudgetReservation, BudgetReservation.id == UsageEntry.reservation_id)
            .where(
                UsageEntry.review_run_id == run_id,
                UsageEntry.provider == LlmProvider.OPENAI.value,
            )
        )
        calls, charged, total = found.one()
    return total if calls and calls == charged else None
