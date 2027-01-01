"""Helpers for the tests of the LLM client: a run that may be processed, and
providers that do what the test says. Nobody talks to OpenAI.

The gate, the settler and the database are the real ones.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from app.core.config import Settings
from app.llm.client import LlmClient
from app.llm.providers import Provider
from app.llm.types import (
    LlmRequest,
    ProviderAnswer,
    ProviderRequest,
    ReportedUsage,
    ToolCall,
    ToolSpec,
)
from app.models import LlmTask, Repository, ReviewRun, ReviewRunStatus
from app.repositories.budgets import BudgetLimits
from app.services.budget import UnsavedAnswers
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from app.services.consents import RequestRecord
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.budget import TEST_MODEL, insert_price

SettingsFactory = Callable[..., Settings]
PLENTY = Decimal(1000)
NOTHING = Decimal(0)

# Found in a log line, an exception or a table, one of these is a leak.
INSTRUCTIONS = "INSTRUCTIONS-MARKER-4f1a"
CONTENT = "CONTENT-MARKER-77be"
ANSWER = "ANSWER-MARKER-c03d"
ERROR = "ERROR-MARKER-e9a2"
# A dummy. No provider of the tests has anybody to show it to.
# DUMMY, TEST-ONLY VALUE - not a secret.
# pragma: allowlist nextline secret
API_KEY = "KEY-MARKER-5d12"
MARKERS = (INSTRUCTIONS, CONTENT, ANSWER, ERROR, API_KEY)

SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
TOOL = ToolSpec("read_file", "Reads a part of a file.", SCHEMA)
CALL = ToolCall("call_1", "read_file", f'{{"path": "{ANSWER}"}}')

# 100 in and 100 out cost this at the price of the tests.
USAGE = ReportedUsage(100, 0, 0, 100)
USAGE_COST = Decimal("0.001")


def answer(**changes: Any) -> ProviderAnswer:
    values: dict[str, Any] = {"text": ANSWER, "truncated": False, "usage": USAGE}
    return ProviderAnswer(**{**values, **changes})


Script = Callable[[ProviderRequest], Awaitable[ProviderAnswer]]


@dataclass
class ScriptedProvider:
    """Stands in for OpenAI, and counts how often it was asked."""

    script: Script | None = None
    requests: list[ProviderRequest] = field(default_factory=list)

    async def answer(self, request: ProviderRequest) -> ProviderAnswer:
        self.requests.append(request)
        if self.script is None:
            return answer()
        return await self.script(request)


def answering(**changes: Any) -> ScriptedProvider:
    async def script(request: ProviderRequest) -> ProviderAnswer:
        return answer(**changes)

    return ScriptedProvider(script)


def failing(error: BaseException) -> ScriptedProvider:
    async def script(request: ProviderRequest) -> ProviderAnswer:
        raise error

    return ScriptedProvider(script)


@dataclass
class HangingProvider:
    """Never answers. ``asked`` is set once the request has arrived."""

    asked: asyncio.Event = field(default_factory=asyncio.Event)
    count: int = 0

    async def answer(self, request: ProviderRequest) -> ProviderAnswer:
        self.count += 1
        self.asked.set()
        await asyncio.Event().wait()
        raise AssertionError("nobody sets that event")


@dataclass
class LlmWorld:
    t: TwoTenants
    factory: SessionFactory
    make_settings: SettingsFactory
    run_id: int
    unsaved: UnsavedAnswers = field(default_factory=UnsavedAnswers)

    @property
    def repository_id(self) -> int:
        return self.t.repo_a

    def settings(self, **changes: Any) -> Settings:
        values = {
            "openai_live": True,
            "openai_api_key": API_KEY,
            "llm_model": TEST_MODEL,
            **changes,
        }
        return self.make_settings(**values)

    def settler(self) -> BudgetSettler:
        return BudgetSettler(self.factory, unsaved=self.unsaved)

    def gate(self, limit: Decimal = PLENTY) -> BudgetGate:
        limits = BudgetLimits(
            global_day=PLENTY, global_month=PLENTY, account_month=limit
        )
        return BudgetGate(self.factory, limits=limits, unsaved=self.unsaved)

    def client(
        self,
        provider: Provider | None,
        *,
        settings: dict[str, Any] | None = None,
        gate: BudgetGate | None = None,
        settler: BudgetSettler | None = None,
        **changes: Any,
    ) -> LlmClient:
        return LlmClient(
            self.factory,
            self.settings(**(settings or {})),
            gate=gate or self.gate(),
            settler=settler or self.settler(),
            text_version="v1",
            live_provider=provider,
            **changes,
        )

    def request(self, **changes: Any) -> LlmRequest:
        values: dict[str, Any] = {
            "repository_id": self.repository_id,
            "review_run_id": self.run_id,
            "task": LlmTask.REVIEW,
            "instructions": INSTRUCTIONS,
            "content": CONTENT,
        }
        return LlmRequest(**{**values, **changes})

    async def add_run(self, delivery_id: str) -> int:
        """With the snapshot an event of this moment would have."""
        async with self.factory() as session, session.begin():
            repository = await session.get_one(Repository, self.repository_id)
            consent = await session.scalar(
                text("SELECT id FROM repo_consents WHERE revoked_at IS NULL")
            )
            run = ReviewRun(
                repository_id=repository.id,
                installation_id=repository.installation_id,
                delivery_id=delivery_id,
                pull_request_number=1,
                status=ReviewRunStatus.RUNNING,
                event_received_at=self.t.world.clock(),
                authorized_consent_id=consent,
                authorized_switch_on_number=repository.reviews_switch_on_number,
            )
            session.add(run)
            await session.flush()
            return run.id

    async def withdraw_consent(self) -> None:
        request = RequestRecord(method="DELETE", route="/x", request_id="request-0001")
        await self.t.world.consent().withdraw(
            self.t.alice, self.repository_id, request=request
        )

    async def execute(self, statement: str, **values: Any) -> None:
        async with self.factory() as session, session.begin():
            await session.execute(text(statement), values)

    async def rows(self, statement: str) -> list[Any]:
        async with self.factory() as session:
            return list((await session.execute(text(statement))).all())

    async def reservations(self) -> list[Any]:
        return await self.rows("SELECT * FROM budget_reservations ORDER BY id")

    async def statuses(self) -> list[str]:
        return [row.status for row in await self.reservations()]

    async def ledger(self) -> list[Any]:
        return await self.rows("SELECT * FROM usage_ledger ORDER BY id")

    async def money(self) -> tuple[Decimal, Decimal]:
        """(reserved, spent). The three budgets have to agree."""
        rows = await self.rows("SELECT reserved_usd, spent_usd FROM budget_periods")
        amounts = {(row.reserved_usd, row.spent_usd) for row in rows}
        if not amounts:
            return NOTHING, NOTHING
        [both] = amounts
        return both

    async def stopped(self) -> bool:
        [row] = await self.rows("SELECT ai_emergency_stop FROM app_settings")
        return bool(row.ai_emergency_stop)


async def llm_world(
    factory: SessionFactory, make_settings: SettingsFactory
) -> LlmWorld:
    """A repository with consent and a running review, AI switched on, a price."""
    t = await two_tenants(factory)
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)
    world = LlmWorld(t=t, factory=factory, make_settings=make_settings, run_id=0)
    world.run_id = await world.add_run("delivery-of-the-run")
    async with factory() as session, session.begin():
        await insert_price(session)
        await session.execute(text("UPDATE app_settings SET ai_enabled = true"))
    return world
