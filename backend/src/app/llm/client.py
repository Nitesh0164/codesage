"""The one door to a language model.

    1. real or simulated?     OPENAI_LIVE and ai_enabled, read for every call
    2. may this run go on?    consent, switch, state of the run
    3. how long is it?        measured before anything is sent
    4. has the run room?      the tokens of all its calls
    5. reserve                the worst case, in all three budgets
    6. ask 1 and 2 again      time has passed
    7. dispatch               committed: from here on it may have cost money
    8. send                   ONE request, with a time limit
    9. settle                 what it did cost, or the worst case
   10. usage ledger           what kind of call it was and how it went
   11. trace                  the same numbers for Langfuse, if that is set up

**One reservation, one request.** Nothing is ever sent again here. Whoever wants
another attempt asks again, and that takes a reservation of its own.

**Every way out closes the book.** Before ``dispatch`` the reservation is
released. After it, it is settled, also when the job is cancelled in the middle.
If even that fails, the clean-up does it later, and never with less than is
known: an answer whose cost could not be stored is kept (``UnsavedAnswers``).

**A simulated answer** costs nothing and reserves nothing. It is given whenever
one of the two switches is off, and it says so (``simulated``). The other way
round there is no way: with both switches on, a missing provider is a refusal.

Nothing that was sent or answered gets into a log line or an exception: of an
error only its kind is kept. Who calls this must do the same with the answer.
"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import Enum
from typing import cast

import httpcore
import httpcore2
import httpx
import httpx2
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ReasoningEffort, Settings
from app.core.money import InvalidUsageError, TokenUsage
from app.core.no_contact import prove_no_contact
from app.llm.providers import FakeProvider, Provider, ProviderHttpError
from app.llm.tokens import is_sendable, max_input_tokens
from app.llm.tracing import CallTrace, Tracer
from app.llm.types import (
    EarlierAnswer,
    LlmAnswer,
    LlmFailure,
    LlmRefusal,
    LlmRequest,
    LlmResult,
    ProviderAnswer,
    ProviderRequest,
    ReportedUsage,
)
from app.models import LlmOutcome, LlmTask
from app.models.usage_ledger import LlmProvider
from app.repositories.app_settings import read_switches
from app.repositories.context import SystemContext
from app.repositories.review_runs import may_process_run, may_run_tests
from app.repositories.usage_ledger import (
    RunTokens,
    add_entry,
    charged_usd,
    lock_run_tokens,
    tokens_of_run,
)
from app.services.budget import DISPATCHED_GRACE, Dispatch, Refusal, Reserved
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler

log = structlog.get_logger(__name__)

LLM = SystemContext("llm_client")
TRACE_COST_SECONDS = 2.0

# The clean-up charges a call in full once it is DISPATCHED_GRACE past its
# expiry. A call has to be over well before that.
CALL_TIMEOUT = timedelta(minutes=2)
# Simulated calls: how many runs are remembered.
_MAX_FAKE_RUNS = 1_000

_RESERVE_REFUSED = {
    Refusal.NO_ACCOUNT: LlmRefusal.NOT_AUTHORIZED,
    Refusal.WRONG_RUN: LlmRefusal.NOT_AUTHORIZED,
    Refusal.TRY_AGAIN: LlmRefusal.TRY_AGAIN,
    # Gone as soon as the answer is stored: tried every half minute.
    Refusal.UNSAVED_ANSWER: LlmRefusal.TRY_AGAIN,
}
_DISPATCH_REFUSED = {Dispatch.EMERGENCY_STOP: LlmRefusal.BUDGET}

# The OpenAI SDK uses httpx2, a library with classes of its own.
_TIMEOUTS = (
    TimeoutError,
    httpx.TimeoutException,
    httpcore.TimeoutException,
    httpx2.TimeoutException,
    httpcore2.TimeoutException,
)
_LOST = (
    OSError,
    httpx.TransportError,
    httpcore.NetworkError,
    httpx2.TransportError,
    httpcore2.NetworkError,
)


class RunStage(Enum):
    """Which question is asked before a call. One of two fixed ones: nobody brings a
    question of their own."""

    # A review under way.
    REVIEW = "review"
    # Its tests, after it is completed. For the worker of the sandbox only. Only a run
    # with a generated test may ask. That what it asks for is a repair of that test, and
    # one only, is up to ``app.services.sandbox_runs``: this client cannot tell.
    SANDBOX = "sandbox"


@dataclass(frozen=True)
class _Sent:
    """What came of the one request. Exactly one of the two is None.

    The error is not in ``repr``: it may quote what was sent."""

    answer: ProviderAnswer | None
    error: BaseException | None
    duration_ms: int

    def __repr__(self) -> str:
        return f"_Sent(duration_ms={self.duration_ms})"


class LlmClient:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        gate: BudgetGate,
        settler: BudgetSettler,
        text_version: str,
        live_provider: Provider | None = None,
        call_timeout: timedelta = CALL_TIMEOUT,
        timer: Callable[[], float] = time.monotonic,
        fake_provider: FakeProvider | None = None,
        tracer: Tracer | None = None,
        stage: RunStage = RunStage.REVIEW,
    ) -> None:
        """``gate`` and ``settler`` have to share their ``UnsavedAnswers``.

        ``fake_provider`` is for a script. Its answers are always marked as
        simulated."""
        if not timedelta(0) < call_timeout < DISPATCHED_GRACE:
            raise ValueError("a call has to end before the clean-up charges it")
        if isinstance(live_provider, FakeProvider):
            # Its answers would be taken for real ones, and charged.
            raise ValueError("the fake provider is no live provider")
        self._sessions = session_factory
        self._settings = settings
        self._gate = gate
        self._settler = settler
        self._text_version = text_version
        self._live_provider = live_provider
        self._timeout = call_timeout.total_seconds()
        self._timer = timer
        self._fake = fake_provider or FakeProvider()
        self._fake_runs = _FakeRuns()
        self._tracer = tracer
        self._stage = stage
        # While the tokens of a run are counted, one connection waits for
        # another one. One such pair at a time: many of them could take every
        # connection of the pool and then wait for each other.
        self._reserving = asyncio.Lock()

    async def ask(self, request: LlmRequest) -> LlmResult:
        """One call for one run. Never raises what the provider raised.

        An error of the database before the request is sent is raised; then
        nothing was sent. If a job is cancelled at the very moment its
        reservation is committed, nobody here knows that one: the clean-up
        releases it.
        """
        async with self._sessions() as session:
            live = await self._is_live(session)
            if live and self._live_provider is None:
                return _refuse(request, LlmRefusal.NO_PROVIDER, "no_live_provider")
            if not await self._may_process(session, request):
                return _refuse(request, LlmRefusal.NOT_AUTHORIZED, "run_not_allowed")
        if not is_sendable(
            request.instructions,
            request.content,
            tools=request.tools,
            output=request.output,
            turns=request.turns,
        ):
            # It would fail after the dispatch, and be charged in full.
            return _refuse(request, LlmRefusal.INPUT_NOT_TEXT, "input_not_text")
        measured = max_input_tokens(
            request.instructions,
            request.content,
            tools=request.tools,
            output=request.output,
            turns=request.turns,
        )
        if measured > self._settings.llm_max_input_tokens_per_call:
            return _refuse(
                request,
                LlmRefusal.INPUT_TOO_LARGE,
                "input_too_large",
                measured_input_tokens=measured,
            )
        if live and self._live_provider is not None:
            return await self._ask_live(request, self._live_provider, measured)
        return await self._ask_fake(request, measured)

    # --- Questions ------------------------------------------------------------------

    async def _is_live(self, session: AsyncSession) -> bool:
        """Both switches. The emergency stop is not asked here: with it on, a
        real call is refused by the budget, and not quietly simulated."""
        switches = await read_switches(session, LLM)
        return self._settings.openai_live is True and switches.ai_enabled is True

    async def _may_process(self, session: AsyncSession, request: LlmRequest) -> bool:
        ask = may_process_run
        if self._stage is not RunStage.REVIEW:
            if request.task is not LlmTask.TESTS:
                # A finished run is reviewed by nobody.
                return False
            ask = may_run_tests
        return await ask(
            session,
            LLM,
            run_id=request.review_run_id,
            repository_id=request.repository_id,
            current_version=self._text_version,
        )

    def _has_room(self, used: RunTokens, measured: int) -> bool:
        settings = self._settings
        return (
            used.input_tokens + measured <= settings.llm_max_input_tokens_per_run
            and used.output_tokens + settings.llm_max_output_tokens_per_call
            <= settings.llm_max_output_tokens_per_run
        )

    # --- Simulated ------------------------------------------------------------------

    async def _ask_fake(self, request: LlmRequest, measured: int) -> LlmResult:
        run_id = request.review_run_id
        if not self._has_room(self._fake_runs.used(run_id), measured):
            return _refuse(request, LlmRefusal.RUN_LIMIT, "run_limit")
        # The same as with real calls: first the most it can use, and what it did
        # use afterwards. No `await` since the question, so nobody got in between.
        most = self._settings.llm_max_output_tokens_per_call
        self._fake_runs.add(run_id, measured, most)
        sent = await self._send(self._fake, self._provider_request(request))
        outcome, _, usage = _read(sent)
        if usage is not None:
            self._fake_runs.add(
                run_id, usage.input_tokens - measured, usage.output_tokens - most
            )
        await self._record(request, LlmProvider.FAKE, None, outcome, sent)
        return self._result(outcome, sent, simulated=True)

    # --- Real -----------------------------------------------------------------------

    async def _ask_live(
        self, request: LlmRequest, provider: Provider, measured: int
    ) -> LlmResult:
        reserved: Reserved | Refusal | None = None
        may_send = False
        try:
            async with self._reserving, self._sessions() as session:
                await lock_run_tokens(session, LLM, request.review_run_id)
                used = await tokens_of_run(session, LLM, request.review_run_id)
                if not self._has_room(used, measured):
                    return _refuse(request, LlmRefusal.RUN_LIMIT, "run_limit")
                # In a transaction of its own, so the next one who gets the
                # lock sees this reservation.
                reserved = await self._gate.reserve(
                    repository_id=request.repository_id,
                    model=self._settings.llm_model,
                    input_tokens=measured,
                    max_output_tokens=self._settings.llm_max_output_tokens_per_call,
                    review_run_id=request.review_run_id,
                )
                # Fails if the connection, and with it the lock, got lost.
                await session.commit()
            if isinstance(reserved, Refusal):
                refusal = _RESERVE_REFUSED.get(reserved, LlmRefusal.BUDGET)
                return _refuse(request, refusal, reserved.value)

            async with self._sessions() as session:
                if not await self._is_live(session):
                    return _refuse(request, LlmRefusal.NOT_AUTHORIZED, "ai_off")
                if not await self._may_process(session, request):
                    return _refuse(
                        request, LlmRefusal.NOT_AUTHORIZED, "run_not_allowed"
                    )
            # Asks for the emergency stop once more, in the database.
            go = await self._gate.dispatch(reserved.reservation_id)
            if go is not Dispatch.GO:
                refusal = _DISPATCH_REFUSED.get(go, LlmRefusal.TRY_AGAIN)
                return _refuse(request, refusal, go.value)
            may_send = True
        finally:
            if isinstance(reserved, Reserved) and not may_send:
                await self._release(reserved.reservation_id)

        # No `await` between the permission and the call.
        sent = await self._send(provider, self._provider_request(request))
        reservation_id = reserved.reservation_id
        outcome = await self._settle(reservation_id, sent)
        await self._record(request, LlmProvider.OPENAI, reservation_id, outcome, sent)
        return self._result(outcome, sent, simulated=False)

    async def _release(self, reservation_id: int) -> None:
        """It was not sent and will not be. If this fails the clean-up does it.

        After a ``dispatch`` of which nobody knows whether it was committed the
        reservation may stand as sent. Then this changes nothing, and it is
        charged in full later.
        """
        try:
            await self._settler.release(reservation_id)
        except Exception as error:
            _log_not_closed(reservation_id, error)

    async def _settle(self, reservation_id: int, sent: _Sent) -> LlmOutcome:
        """Awaited directly, not in a task of its own: if the job is cancelled
        here, the settler has to notice, because it then keeps the answer."""
        outcome, usable, usage = _read(sent)
        try:
            if usage is not None:
                await self._settler.settle(reservation_id, usage)
            elif not usable:
                await self._settler.charge_unusable_usage(reservation_id)
            else:
                proof = sent.error and prove_no_contact(sent.error, reservation_id)
                if proof:
                    await self._settler.not_charged(reservation_id, proof)
                else:
                    await self._settler.charge_in_full(reservation_id)
        except Exception as error:
            # The settler keeps what it knows, and the clean-up charges the rest
            # in full. The answer is paid for either way, so it is not lost.
            _log_not_closed(reservation_id, error)
        return outcome

    # --- Both -----------------------------------------------------------------------

    def _provider_request(self, request: LlmRequest) -> ProviderRequest:
        return ProviderRequest(
            model=self._settings.llm_model,
            reasoning_effort=self._effort(request.task),
            max_output_tokens=self._settings.llm_max_output_tokens_per_call,
            instructions=request.instructions,
            content=request.content,
            tools=request.tools,
            output=request.output,
            turns=request.turns,
        )

    def _effort(self, task: LlmTask) -> ReasoningEffort:
        if task is LlmTask.TESTS:
            return self._settings.llm_reasoning_effort_tests
        return self._settings.llm_reasoning_effort_review

    async def _send(self, provider: Provider, request: ProviderRequest) -> _Sent:
        """The only place that calls a provider.

        Nothing else is in the `try`: its error may become the proof that the
        request never left. And the error is handed on as a value: whatever
        went wrong later would otherwise carry it along as its context.
        """
        answer: ProviderAnswer | None = None
        caught: BaseException | None = None
        started = self._timer()
        try:
            async with asyncio.timeout(self._timeout):
                answer = await provider.answer(request)
        except BaseException as error:
            caught = error
        duration = max(0, round((self._timer() - started) * 1000))
        return _Sent(answer=answer, error=caught, duration_ms=duration)

    async def _record(
        self,
        request: LlmRequest,
        provider: LlmProvider,
        reservation_id: int | None,
        outcome: LlmOutcome,
        sent: _Sent,
    ) -> None:
        """The ledger comes last and decides nothing: the money is settled."""
        http_status = None
        if isinstance(sent.error, ProviderHttpError):
            http_status = sent.error.http_status
        log.info(
            "llm_call_finished",
            reservation_id=reservation_id,
            repository_id=request.repository_id,
            review_run_id=request.review_run_id,
            provider=provider.value,
            outcome=outcome.value,
            http_status=http_status,
            duration_ms=sent.duration_ms,
        )
        try:
            async with self._sessions() as session, session.begin():
                await add_entry(
                    session,
                    LLM,
                    reservation_id=reservation_id,
                    repository_id=request.repository_id,
                    review_run_id=request.review_run_id,
                    provider=provider,
                    model=self._settings.llm_model,
                    task=request.task,
                    reasoning_effort=self._effort(request.task),
                    outcome=outcome,
                    http_status=http_status,
                    duration_ms=sent.duration_ms,
                )
        except Exception as error:
            log.error(
                "llm_ledger_failed",
                reservation_id=reservation_id,
                review_run_id=request.review_run_id,
                error_type=type(error).__name__,
            )
        if self._tracer is not None:
            await self._trace(self._tracer, request, reservation_id, outcome, sent)

    async def _trace(
        self,
        tracer: Tracer,
        request: LlmRequest,
        reservation_id: int | None,
        outcome: LlmOutcome,
        sent: _Sent,
    ) -> None:
        """Ids, numbers and fixed words, see ``tracing``."""
        cost: Decimal | None = None
        if reservation_id is None:
            cost = Decimal(0)
        else:
            try:
                # The answer is paid for. It does not wait long for a number.
                async with (
                    asyncio.timeout(TRACE_COST_SECONDS),
                    self._sessions() as session,
                ):
                    cost = await charged_usd(session, LLM, reservation_id)
            except Exception as error:
                log.warning(
                    "llm_trace_without_cost",
                    reservation_id=reservation_id,
                    error_type=type(error).__name__,
                )
        _, _, usage = _read(sent)
        tracer.record(
            CallTrace(
                review_run_id=request.review_run_id,
                task=request.task,
                model=self._settings.llm_model,
                reasoning_effort=self._effort(request.task),
                outcome=outcome,
                usage=usage,
                cost_usd=cost,
                duration_ms=sent.duration_ms,
                simulated=reservation_id is None,
            )
        )

    def _result(
        self, outcome: LlmOutcome, sent: _Sent, *, simulated: bool
    ) -> LlmResult:
        if sent.error is not None and not isinstance(sent.error, Exception):
            # The job was cancelled, or the process is ending. Everything is on
            # record, so now it may.
            raise sent.error
        answer = sent.answer
        if answer is None or outcome not in (
            LlmOutcome.ANSWERED,
            LlmOutcome.TRUNCATED,
        ):
            return LlmFailure(outcome)
        if answer.truncated or not answer.tool_calls or answer.items is None:
            return LlmAnswer(
                text=answer.text, truncated=answer.truncated, simulated=simulated
            )
        _, _, usage = _read(sent)
        # Not reported: it cannot have written more than it was allowed to.
        most = self._settings.llm_max_output_tokens_per_call
        return LlmAnswer(
            text=answer.text,
            truncated=False,
            simulated=simulated,
            tool_calls=answer.tool_calls,
            earlier=EarlierAnswer(
                items=answer.items,
                call_ids=tuple(call.call_id for call in answer.tool_calls),
                output_tokens=most if usage is None else usage.output_tokens,
            ),
        )


class _FakeRuns:
    """The tokens of simulated calls, in memory: they are no money, so a
    restart may forget them. The oldest runs are forgotten first."""

    def __init__(self) -> None:
        self._runs: OrderedDict[int, RunTokens] = OrderedDict()

    def used(self, run_id: int) -> RunTokens:
        return self._runs.get(run_id, RunTokens(0, 0))

    def add(self, run_id: int, input_tokens: int, output_tokens: int) -> None:
        before = self.used(run_id)
        self._runs[run_id] = RunTokens(
            before.input_tokens + input_tokens, before.output_tokens + output_tokens
        )
        self._runs.move_to_end(run_id)
        while len(self._runs) > _MAX_FAKE_RUNS:
            self._runs.popitem(last=False)


def _read(sent: _Sent) -> tuple[LlmOutcome, bool, TokenUsage | None]:
    """(how it went, whether the reported usage can be true, the usage).

    No usage and "can be true": there is none, so the worst case is charged."""
    if sent.error is not None:
        return _outcome_of(sent.error), True, None
    answer = sent.answer
    if type(answer) is not ProviderAnswer:
        # A fault of the provider's code. It was sent all the same.
        return LlmOutcome.UNUSABLE, True, None
    usage: TokenUsage | None = None
    if answer.usage is not None:
        try:
            usage = _checked(answer.usage)
        except InvalidUsageError:
            return LlmOutcome.UNUSABLE, False, None
    if type(answer.text) is not str:
        return LlmOutcome.UNUSABLE, True, usage
    if answer.truncated:
        return LlmOutcome.TRUNCATED, True, usage
    if answer.tool_calls:
        # Without the answer itself nobody could send the results.
        complete = type(answer.items) is str
        outcome = LlmOutcome.ANSWERED if complete else LlmOutcome.UNUSABLE
        return outcome, True, usage
    if not answer.text.strip():
        return LlmOutcome.UNUSABLE, True, usage
    return LlmOutcome.ANSWERED, True, usage


def _checked(reported: object) -> TokenUsage:
    if type(reported) is not ReportedUsage:
        # Something else was handed through. What it says may be more than was
        # reserved, and nobody can read it.
        raise InvalidUsageError("not a usage report")
    # It checks the types itself: these are whatever was reported.
    return TokenUsage(
        input_tokens=cast(int, reported.input_tokens),
        cached_input_tokens=cast(int, reported.cached_input_tokens),
        cache_write_tokens=cast(int, reported.cache_write_tokens),
        output_tokens=cast(int, reported.output_tokens),
    )


def _outcome_of(error: BaseException) -> LlmOutcome:
    """For the record only. What is charged does not depend on it."""
    if isinstance(error, ProviderHttpError):
        return LlmOutcome.HTTP_ERROR
    # The reservation does not matter here: the proof is not kept.
    if prove_no_contact(error, 0) is not None:
        return LlmOutcome.NEVER_CONNECTED
    if not isinstance(error, Exception):
        # Cancelled: we were the ones who hung up.
        return LlmOutcome.CONNECTION_LOST
    causes = list(_causes(error))
    if any(isinstance(cause, _TIMEOUTS) for cause in causes):
        return LlmOutcome.TIMEOUT
    if any(isinstance(cause, _LOST) for cause in causes):
        return LlmOutcome.CONNECTION_LOST
    return LlmOutcome.UNUSABLE


def _causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _refuse(
    request: LlmRequest, refusal: LlmRefusal, reason: str, **counts: int
) -> LlmRefusal:
    log.warning(
        "llm_call_refused",
        repository_id=request.repository_id,
        review_run_id=request.review_run_id,
        refusal=refusal.value,
        reason=reason,
        **counts,
    )
    return refusal


def _log_not_closed(reservation_id: int, error: Exception) -> None:
    log.error(
        "llm_reservation_not_closed",
        reservation_id=reservation_id,
        error_type=type(error).__name__,
    )
