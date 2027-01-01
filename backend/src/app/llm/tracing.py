"""One trace entry per call to a language model, for Langfuse. Numbers and fixed
words only.

``CallTrace`` is everything that is ever sent, and it has no field for a text, a
path or a name: what is not handed over here cannot get there. Off unless all
three settings are there.

**Not the SDK of Langfuse.** It registers a tracer for the whole process, and other
libraries (FastAPI among them) then begin to report to it on their own. It also
reads some twenty environment variables and starts threads. This is one POST to the
address the SDK uses itself, with OpenTelemetry's JSON as its body.

**A review never waits for it.** ``record`` puts the entry on a list and returns. A
task of its own sends the list every few seconds. Whatever goes wrong there costs
entries, never a review: they are not sent again, and above ``MAX_WAITING`` new ones
are dropped. The record that counts is ``usage_ledger``.
"""

import asyncio
import contextlib
import hashlib
import json
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

import httpx
import structlog

from app.core.config import ReasoningEffort, Settings
from app.core.money import TokenUsage
from app.models import LlmOutcome, LlmTask

log = structlog.get_logger(__name__)

MAX_WAITING = 1_000
MAX_PER_REQUEST = 50
SEND_EVERY_SECONDS = 5.0
# Of one request, however slowly the other side answers.
SEND_TIMEOUT_SECONDS = 10.0
# At the end of the process, for everything that still waits.
LAST_SEND_SECONDS = 3.0

TRACES_PATH = "/api/public/otel/v1/traces"
_SCOPE = "codesage"
_WENT_WELL = (LlmOutcome.ANSWERED, LlmOutcome.TRUNCATED)


@dataclass(frozen=True)
class CallTrace:
    review_run_id: int
    task: LlmTask
    # From our settings, not from the answer.
    model: str
    reasoning_effort: ReasoningEffort
    outcome: LlmOutcome
    # None: not reported, or it cannot be true.
    usage: TokenUsage | None
    # What was charged. None: not known here.
    cost_usd: Decimal | None
    duration_ms: int
    simulated: bool


class Tracer:
    """``start`` it once, ``aclose`` it at the end. Both in the same event loop."""

    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        environment: str,
        transport: httpx.AsyncBaseTransport | None = None,
        send_every: float = SEND_EVERY_SECONDS,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
        last_send: float = LAST_SEND_SECONDS,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        """``transport`` and the times are for tests only."""
        self._url = host + TRACES_PATH
        self._environment = environment
        self._send_every = send_every
        self._send_timeout = send_timeout
        self._last_send = last_send
        self._now_ns = now_ns
        self._client = httpx.AsyncClient(
            auth=httpx.BasicAuth(public_key, secret_key),
            # Without it Langfuse shows the entries minutes later.
            headers={"x-langfuse-ingestion-version": "4"},
            timeout=send_timeout,
            # The keys go to this address and to no other.
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        self._waiting: deque[dict[str, object]] = deque()
        self._dropped = 0
        self._news = asyncio.Event()
        self._closing = asyncio.Event()
        self._sending: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._sending is None:
            self._sending = asyncio.create_task(self._send_until_closed())

    def record(self, call: CallTrace) -> None:
        """Never waits and never raises."""
        if self._closing.is_set() or len(self._waiting) >= MAX_WAITING:
            self._dropped += 1
            return
        try:
            self._waiting.append(_span(call, ended_ns=self._now_ns()))
        except Exception as error:
            log.error("llm_trace_not_made", error_type=type(error).__name__)
            return
        self._news.set()

    async def aclose(self) -> None:
        """Sends what still waits, for a few seconds at most."""
        self._closing.set()
        self._news.set()
        if self._sending is not None:
            await asyncio.wait({self._sending}, timeout=self._last_send)
            self._sending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sending
        self._dropped += len(self._waiting)
        self._waiting.clear()
        self._report_dropped()
        await self._client.aclose()

    async def _send_until_closed(self) -> None:
        while True:
            await self._news.wait()
            # A review makes several calls: they go together.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._send_every):
                    await self._closing.wait()
            self._news.clear()
            while self._waiting:
                count = min(len(self._waiting), MAX_PER_REQUEST)
                await self._send([self._waiting.popleft() for _ in range(count)])
            self._report_dropped()
            if self._closing.is_set():
                return

    async def _send(self, spans: list[dict[str, object]]) -> None:
        """Once. Of an error only its kind is kept: it may quote the request."""
        status: int | None = None
        problem: str | None = None
        try:
            async with (
                asyncio.timeout(self._send_timeout),
                # The answer is not read: only its status matters.
                self._client.stream(
                    "POST", self._url, json=_body(spans, self._environment)
                ) as response,
            ):
                status = response.status_code
        except Exception as error:
            problem = type(error).__name__
        if problem is not None or status is None or not 200 <= status < 300:
            log.warning(
                "llm_traces_not_sent",
                count=len(spans),
                http_status=status,
                error_type=problem,
            )

    def _report_dropped(self) -> None:
        if self._dropped:
            log.warning("llm_traces_dropped", count=self._dropped)
            self._dropped = 0


def build_tracer(settings: Settings) -> Tracer | None:
    """None: switched off, which is the default. Settings come all or none."""
    host = settings.langfuse_host
    public_key = settings.langfuse_public_key
    secret_key = settings.langfuse_secret_key
    if host is None or public_key is None or secret_key is None:
        return None
    return Tracer(
        host=host,
        public_key=public_key,
        secret_key=secret_key.get_secret_value(),
        environment=settings.app_env.value,
    )


# --- OpenTelemetry's JSON ---------------------------------------------------------


def _body(spans: list[dict[str, object]], environment: str) -> dict[str, object]:
    resource = [
        _attribute("service.name", "codesage"),
        _attribute("langfuse.environment", environment),
    ]
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": resource},
                "scopeSpans": [{"scope": {"name": _SCOPE}, "spans": spans}],
            }
        ]
    }


def _span(call: CallTrace, *, ended_ns: int) -> dict[str, object]:
    started_ns = ended_ns - call.duration_ms * 1_000_000
    task, outcome = call.task.value, call.outcome.value
    about = "langfuse.observation."
    attributes = [
        _attribute("langfuse.trace.name", "review_run"),
        _attribute(about + "type", "generation"),
        _attribute(
            about + "level", "DEFAULT" if call.outcome in _WENT_WELL else "WARNING"
        ),
        _attribute(about + "metadata.review_run_id", call.review_run_id),
        _attribute(about + "metadata.task", task),
        _attribute(about + "metadata.model", call.model),
        _attribute(about + "metadata.reasoning_effort", call.reasoning_effort),
        _attribute(about + "metadata.outcome", outcome),
        _attribute(about + "metadata.simulated", call.simulated),
        _attribute(about + "metadata.cost_known", call.cost_usd is not None),
    ]
    if call.usage is not None:
        attributes.append(_attribute(about + "usage_details", _usage(call.usage)))
    if call.cost_usd is not None:
        # Langfuse works out a cost of its own for a model it knows. So it gets the
        # name in this field only together with what was really charged.
        attributes.append(_attribute(about + "model.name", call.model))
        # Written by hand: the exact number, not the nearest float.
        cost = f'{{"total": {call.cost_usd:f}}}'
        attributes.append(_attribute(about + "cost_details", cost))
    return {
        "traceId": _trace_id(call.review_run_id),
        "spanId": secrets.token_hex(8),
        "name": f"llm_{task}",
        "kind": 3,
        "startTimeUnixNano": str(started_ns),
        "endTimeUnixNano": str(ended_ns),
        "attributes": attributes,
        "status": {},
    }


def _trace_id(review_run_id: int) -> str:
    """The same for every call of a run, so Langfuse shows them together."""
    return hashlib.sha256(f"codesage:run:{review_run_id}".encode()).hexdigest()[:32]


def _usage(usage: TokenUsage) -> str:
    """Parts that do not overlap: Langfuse adds them up."""
    plain = usage.input_tokens - usage.cached_input_tokens - usage.cache_write_tokens
    return json.dumps(
        {
            "input": plain,
            "input_cached_tokens": usage.cached_input_tokens,
            "input_cache_creation": usage.cache_write_tokens,
            "output": usage.output_tokens,
            "total": usage.input_tokens + usage.output_tokens,
        }
    )


def _attribute(key: str, value: str | int | bool) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        # 64 bits are a text in this format.
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": value}}
