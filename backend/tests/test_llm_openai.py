"""The provider that asks OpenAI (``app.llm.openai_provider``).

The SDK is the real one. Below it stands a transport that answers from memory, or a
port of this machine on which nobody listens. Nothing ever leaves this machine.
"""

import asyncio
import io
import json
import logging
import socket
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from app.core.logging import configure_logging
from app.core.no_contact import prove_no_contact
from app.jobs import review_worker, sandbox_worker
from app.llm.client import CALL_TIMEOUT
from app.llm.openai_provider import (
    BASE_URL,
    TIMEOUT,
    OpenAIProvider,
    build_live_provider,
)
from app.llm.providers import ProviderHttpError
from app.llm.tokens import max_input_tokens
from app.llm.types import (
    EarlierAnswer,
    OutputSchema,
    ProviderAnswer,
    ProviderRequest,
    ReportedUsage,
    ToolCall,
    ToolResult,
    Turn,
)
from support.llm import (
    ANSWER,
    API_KEY,
    CONTENT,
    ERROR,
    INSTRUCTIONS,
    MARKERS,
    SCHEMA,
    TOOL,
    SettingsFactory,
)

KEY = SecretStr(API_KEY)
REQUEST = ProviderRequest(
    model="gpt-6-luna",
    reasoning_effort="low",
    max_output_tokens=2_000,
    instructions=INSTRUCTIONS,
    content=CONTENT,
)
TEXT = {
    "type": "message",
    "id": "msg_1",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": ANSWER, "annotations": []}],
}
REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [],
    "encrypted_content": "gAAAA-encrypted",
    # A field this version of the SDK has never heard of.
    "new_field": {"a": 1},
}
TOOL_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "read_file",
    "arguments": '{"path": "a.py"}',
    "status": "completed",
}
USAGE = {
    "input_tokens": 120,
    "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 30},
    "output_tokens": 40,
    "output_tokens_details": {"reasoning_tokens": 10},
    "total_tokens": 160,
}
READ = ReportedUsage(120, 20, 30, 40)
UNREADABLE = ReportedUsage(None, None, None, None)
Handler = Callable[[httpx2.Request], httpx2.Response]


def body(**changes: Any) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "status": "completed",
        "service_tier": "default",
        "model": "gpt-6-luna",
        "output": [TEXT],
        "usage": USAGE,
        **changes,
    }


class Server:
    """Stands in for OpenAI below the SDK, and keeps what arrived."""

    def __init__(self, handler: Handler | None = None) -> None:
        self.handler = handler or (lambda _: httpx2.Response(200, json=body()))
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.handler(request)

    def provider(self) -> OpenAIProvider:
        return OpenAIProvider(KEY, transport=httpx2.MockTransport(self))

    def sent(self) -> dict[str, Any]:
        (request,) = self.requests
        sent = json.loads(request.content)
        assert isinstance(sent, dict)
        return sent


async def ask(
    response: dict[str, Any], request: ProviderRequest = REQUEST
) -> ProviderAnswer:
    server = Server(lambda _: httpx2.Response(200, json=response))
    return await server.provider().answer(request)


# --- What is sent -------------------------------------------------------------------


async def test_the_whole_request() -> None:
    """Everything, so a parameter that is added is seen here."""
    server = Server()

    await server.provider().answer(REQUEST)

    (request,) = server.requests
    assert (request.method, str(request.url)) == ("POST", f"{BASE_URL}/responses")
    assert server.sent() == {
        "model": "gpt-6-luna",
        "instructions": INSTRUCTIONS,
        "input": [{"role": "user", "content": CONTENT}],
        "reasoning": {"effort": "low"},
        "max_output_tokens": 2_000,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "service_tier": "default",
        "prompt_cache_options": {"ttl": "30m"},
        "truncation": "disabled",
        "background": False,
        "stream": False,
    }


async def test_tools_a_schema_and_earlier_answers_are_sent() -> None:
    server = Server()
    items = json.dumps([REASONING, TOOL_CALL])
    turn = Turn(EarlierAnswer(items, ("call_1",), 40), (ToolResult("call_1", "x = 1"),))
    request = ProviderRequest(
        model="gpt-6-luna",
        reasoning_effort="high",
        max_output_tokens=500,
        instructions=INSTRUCTIONS,
        content=CONTENT,
        tools=(TOOL,),
        output=OutputSchema("findings", SCHEMA),
        turns=(turn,),
    )

    await server.provider().answer(request)

    sent = server.sent()
    assert sent["tools"] == [
        {
            "type": "function",
            "name": "read_file",
            "description": "Reads a part of a file.",
            "parameters": SCHEMA,
            "strict": True,
        }
    ]
    assert sent["parallel_tool_calls"] is False
    assert sent["text"] == {
        "format": {
            "type": "json_schema",
            "name": "findings",
            "schema": SCHEMA,
            "strict": True,
        }
    }
    # The answer exactly as it came, also what nobody here knows.
    assert sent["input"] == [
        {"role": "user", "content": CONTENT},
        REASONING,
        TOOL_CALL,
        {"type": "function_call_output", "call_id": "call_1", "output": "x = 1"},
    ]
    assert (sent["reasoning"], sent["max_output_tokens"]) == ({"effort": "high"}, 500)


async def test_what_is_measured_covers_what_the_sdk_really_sends() -> None:
    """Without the fixed parameters around it: those are no input."""
    server = Server()
    items = json.dumps([REASONING, TOOL_CALL])
    turn = Turn(EarlierAnswer(items, ("call_1",), 0), (ToolResult("call_1", "x"),))
    request = ProviderRequest(
        **{
            **vars(REQUEST),
            "tools": (TOOL, TOOL),
            "output": OutputSchema("findings", SCHEMA),
            "turns": (turn, turn),
        }
    )

    await server.provider().answer(request)

    sent = server.sent()
    model_input = {key: sent[key] for key in ("instructions", "input", "tools", "text")}
    assert max_input_tokens(
        request.instructions,
        request.content,
        tools=request.tools,
        output=request.output,
        turns=request.turns,
    ) >= len(json.dumps(model_input, separators=(",", ":")))


HEADERS = {
    "host",
    "authorization",
    "accept",
    "accept-encoding",
    "content-type",
    "content-length",
    "user-agent",
    "x-stainless-raw-response",
}


async def test_the_environment_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = "https://elsewhere.example"
    for name, value in {
        "OPENAI_BASE_URL": elsewhere,
        # DUMMY, TEST-ONLY VALUE - not a secret.
        # pragma: allowlist nextline secret
        "OPENAI_API_KEY": "other-key",
        "OPENAI_ADMIN_KEY": "admin-key",
        "OPENAI_ORG_ID": "org-other",
        "OPENAI_PROJECT_ID": "proj-other",
        "OPENAI_CUSTOM_HEADERS": (
            "Authorization: Bearer other\nHost: elsewhere.example\nX-Other: 1\n"
            "Content-Type: text/plain\nContent-Encoding: gzip"
        ),
        "HTTPS_PROXY": elsewhere,
        "HTTP_PROXY": elsewhere,
        "ALL_PROXY": elsewhere,
    }.items():
        monkeypatch.setenv(name, value)
    server = Server()

    await server.provider().answer(REQUEST)

    (request,) = server.requests
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert set(request.headers) == HEADERS
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["host"] == "api.openai.com"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["content-length"] == str(len(request.content))
    assert request.headers["user-agent"] == "CodeSage"


async def test_a_proxy_of_the_environment_is_not_used(
    monkeypatch: pytest.MonkeyPatch, closed_port: int
) -> None:
    """With the real transport: the proxy would answer, our address does not."""
    with socket.socket() as proxy:
        proxy.bind(("127.0.0.1", 0))
        proxy.listen()
        proxy.setblocking(False)
        address = f"http://127.0.0.1:{proxy.getsockname()[1]}"
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, address)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        provider = OpenAIProvider(KEY, base_url=f"http://127.0.0.1:{closed_port}/v1")
        with pytest.raises(Exception, match="Connection error"):
            await provider.answer(REQUEST)
        with pytest.raises(BlockingIOError):
            proxy.accept()


def test_the_time_limits_end_before_the_call_is_given_up() -> None:
    limits = (TIMEOUT.connect, TIMEOUT.write, TIMEOUT.read, TIMEOUT.pool)
    assert all(limit is not None for limit in limits)
    assert max(limit or 0 for limit in limits) < CALL_TIMEOUT.total_seconds()


async def test_the_time_limits_reach_the_transport() -> None:
    server = Server()

    await server.provider().answer(REQUEST)

    assert server.requests[0].extensions["timeout"] == TIMEOUT.as_dict()


# --- One request, whatever happens --------------------------------------------------


@pytest.mark.parametrize("status", [301, 307, 308, 400, 401, 408, 409, 429, 500, 503])
async def test_a_status_is_an_error_and_is_never_tried_again(status: int) -> None:
    headers = {
        "Location": "https://elsewhere.example/v1/responses",
        "x-should-retry": "true",
        "Retry-After": "0",
    }
    answer = {"error": {"message": f"{ERROR} {CONTENT}"}}
    server = Server(lambda _: httpx2.Response(status, headers=headers, json=answer))

    with pytest.raises(ProviderHttpError) as caught:
        await server.provider().answer(REQUEST)

    assert caught.value.http_status == status
    assert len(server.requests) == 1
    # Nobody who logs this error can come across what was sent.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectError("x"),
        httpx2.ConnectTimeout("x"),
        httpx2.ReadTimeout("x"),
        httpx2.ReadError("x"),
        httpx2.RemoteProtocolError("x"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_lost_connection_is_passed_on_and_never_tried_again(
    error: Exception,
) -> None:
    def fail(_: httpx2.Request) -> httpx2.Response:
        raise error

    server = Server(fail)

    with pytest.raises(Exception) as caught:  # noqa: PT011 - the cause counts
        await server.provider().answer(REQUEST)

    assert caught.value.__cause__ is error
    assert len(server.requests) == 1
    # Said by the transport of the tests, not by the one that opens connections.
    assert prove_no_contact(caught.value, 1) is None


@pytest.fixture
def closed_port() -> Iterator[int]:
    """Taken, so nobody else gets it, but nobody listens."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        yield int(taken.getsockname()[1])


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_refused_connection_below_the_real_sdk_is_a_proof(
    closed_port: int, host: str
) -> None:
    provider = OpenAIProvider(KEY, base_url=f"http://{host}:{closed_port}/v1")

    with pytest.raises(Exception, match="Connection error") as caught:
        await provider.answer(REQUEST)

    assert prove_no_contact(caught.value, 1) is not None


async def test_an_opened_connection_without_an_answer_is_no_proof() -> None:
    """Closed by the other side: it may have read everything."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        provider = OpenAIProvider(
            KEY, base_url=f"http://127.0.0.1:{server.getsockname()[1]}/v1"
        )

        task = asyncio.create_task(provider.answer(REQUEST))
        connection, _ = await asyncio.to_thread(server.accept)
        connection.close()
        with pytest.raises(Exception, match="Connection error") as caught:
            await task

    assert prove_no_contact(caught.value, 1) is None


# --- What is read -------------------------------------------------------------------


async def test_a_text() -> None:
    assert await ask(body()) == ProviderAnswer(ANSWER, truncated=False, usage=READ)


async def test_several_texts_are_one_and_remarks_are_left_out() -> None:
    def message(text: str, **more: Any) -> dict[str, Any]:
        part = {"type": "output_text", "text": text}
        return {"type": "message", "content": [part], **more}

    output = [
        message("Let me see.", phase="commentary"),
        REASONING,
        message('{"a":', phase="final_answer"),
        message(" 1}"),
    ]
    assert (await ask(body(output=output))).text == '{"a": 1}'


async def test_tool_calls_come_with_the_answer_to_send_back() -> None:
    answer = await ask(body(output=[REASONING, TOOL_CALL]))

    assert answer.tool_calls == (ToolCall("call_1", "read_file", '{"path": "a.py"}'),)
    assert (answer.text, answer.truncated, answer.usage) == ("", False, READ)
    assert answer.items is not None
    assert json.loads(answer.items) == [REASONING, TOOL_CALL]


async def test_the_arguments_are_not_checked_here() -> None:
    call = {**TOOL_CALL, "name": "rm", "arguments": "not json"}
    answer = await ask(body(output=[call]))
    assert answer.tool_calls == (ToolCall("call_1", "rm", "not json"),)


async def test_a_cut_answer_has_its_text_but_no_tool_calls() -> None:
    answer = await ask(
        body(
            status="incomplete",
            incomplete_details={"reason": "max_output_tokens"},
            output=[REASONING, TEXT, TOOL_CALL],
        )
    )
    assert answer == ProviderAnswer(ANSWER, truncated=True, usage=READ)


REFUSAL = {"type": "message", "content": [{"type": "refusal", "refusal": ERROR}]}


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
        {"status": "incomplete", "incomplete_details": {"reason": "steered"}},
        {"status": "incomplete", "incomplete_details": None},
        {"status": "failed", "error": {"code": "server_error", "message": ERROR}},
        {"status": "cancelled"},
        {"status": "queued"},
        {"status": None},
        {"output": [REFUSAL]},
        {"output": [TEXT, REFUSAL]},
        {"output": []},
        {"output": None},
        {"output": [TEXT, "text"]},
        {"output": [REASONING]},
        {"output": [{"type": "message", "content": None}]},
        {"output": [{"type": "message", "content": ["text"]}]},
        {"output": [{"type": "message", "content": [{"type": "output_text"}]}]},
        {"output": [{**TOOL_CALL, "call_id": None}]},
        {"output": [{**TOOL_CALL, "name": 1}]},
        {"output": [{**TOOL_CALL, "arguments": {"path": "a.py"}}]},
        # Two with one id: a result would not say whose it is.
        {"output": [TOOL_CALL, TOOL_CALL]},
    ],
    ids=str,
)
async def test_no_usable_answer_but_its_usage_is_kept(changes: dict[str, Any]) -> None:
    assert await ask(body(**changes)) == ProviderAnswer("", truncated=False, usage=READ)


async def test_reasoning_without_its_content_cannot_be_continued() -> None:
    bare = {**REASONING, "encrypted_content": None}
    answer = await ask(body(output=[bare, TOOL_CALL]))
    assert answer.tool_calls
    assert answer.items is None
    # An answer that is complete does not need it.
    assert (await ask(body(output=[bare, TEXT]))).text == ANSWER


@pytest.mark.parametrize(
    "content", [b"", b"not json", b"[]", b"null", b"\xff", b"[" * 100_000]
)
async def test_an_unreadable_body_is_an_answer_without_usage(content: bytes) -> None:
    server = Server(lambda _: httpx2.Response(200, content=content))
    answer = await server.provider().answer(REQUEST)
    assert answer == ProviderAnswer("", truncated=False, usage=None)


@pytest.mark.parametrize(
    ("changes", "usage"),
    [
        ({"usage": None}, None),
        ({"usage": "much"}, UNREADABLE),
        ({"usage": {}}, UNREADABLE),
        # What is missing stays missing. Zero would be a claim.
        (
            {"usage": {"input_tokens": 120, "output_tokens": 40}},
            ReportedUsage(120, None, None, 40),
        ),
        (
            {"usage": {**USAGE, "input_tokens_details": {"cached_tokens": 20}}},
            ReportedUsage(120, 20, None, 40),
        ),
        ({"usage": {**USAGE, "output_tokens": "40"}}, ReportedUsage(120, 20, 30, "40")),
        # Another tier has another price.
        ({"service_tier": "priority"}, UNREADABLE),
        ({"service_tier": "flex"}, UNREADABLE),
        ({"service_tier": None}, READ),
    ],
    ids=str,
)
async def test_the_usage_is_passed_on_as_reported(
    changes: dict[str, Any], usage: ReportedUsage | None
) -> None:
    assert (await ask(body(**changes))).usage == usage


@pytest.mark.parametrize(("long", "usage"), [(0, READ), (30, UNREADABLE)])
async def test_a_cache_written_for_twelve_hours_has_no_known_price(
    long: int, usage: ReportedUsage
) -> None:
    details = {
        **USAGE["input_tokens_details"],  # type: ignore[dict-item]
        "cache_write_tokens_details": {"ttl_12h_tokens": long, "ttl_30m_tokens": 0},
    }
    answer = await ask(body(usage={**USAGE, "input_tokens_details": details}))
    assert answer.usage == usage


# --- No content anywhere ------------------------------------------------------------


async def test_nothing_is_logged_even_at_debug(closed_port: int) -> None:
    stream = io.StringIO()
    configure_logging("DEBUG", "json", stream=stream)
    for name in ("openai", "httpx2", "httpcore2"):
        # As OPENAI_LOG=debug would do it.
        logging.getLogger(name).setLevel(logging.DEBUG)
    failing = Server(lambda _: httpx2.Response(400, json={"error": ERROR}))

    answer = await Server().provider().answer(REQUEST)
    with pytest.raises(ProviderHttpError):
        await failing.provider().answer(REQUEST)
    closed = OpenAIProvider(KEY, base_url=f"http://127.0.0.1:{closed_port}/v1")
    with pytest.raises(Exception, match="Connection error"):
        await closed.answer(REQUEST)

    assert stream.getvalue() == ""
    assert not any(marker in repr((answer, REQUEST)) for marker in MARKERS)


def test_what_the_model_wrote_is_in_no_repr() -> None:
    earlier = EarlierAnswer(ANSWER, ("call_1",), 1)
    turn = Turn(earlier, (ToolResult("call_1", CONTENT),))
    call = ToolCall("call_1", ANSWER, ANSWER)
    shown = repr(
        (turn, call, ProviderAnswer(ANSWER, False, None, (call,), items=ANSWER))
    )
    assert not any(marker in shown for marker in MARKERS)


# --- The builder --------------------------------------------------------------------


@pytest.mark.parametrize("key", ["", " ", f"{ERROR} x", f"{ERROR}\n", f"{ERROR}é"])
def test_a_key_that_cannot_be_sent_is_refused_and_not_quoted(key: str) -> None:
    with pytest.raises(ValueError, match="empty or malformed") as caught:
        OpenAIProvider(SecretStr(key))
    assert ERROR not in str(caught.value)


def test_only_both_settings_give_a_live_provider(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert build_live_provider(make_settings()) is None
    assert build_live_provider(make_settings(openai_api_key=API_KEY)) is None
    both = make_settings(openai_live=True, openai_api_key=API_KEY)
    assert isinstance(build_live_provider(both), OpenAIProvider)
    # Past the validation, and with a key the SDK would pick up by itself.
    monkeypatch.setenv("OPENAI_API_KEY", API_KEY)
    for without in (
        both.model_copy(update={"openai_api_key": None}),
        make_settings(openai_live=True, openai_api_key=""),
    ):
        with pytest.raises(ValueError, match="OPENAI_LIVE=true needs OPENAI_API_KEY"):
            build_live_provider(without)


@pytest.mark.parametrize("module", [review_worker, sandbox_worker])
async def test_a_worker_without_the_key_it_needs_does_not_start(
    module: ModuleType, make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before it has anything else, so before it can take a run."""

    def too_far(*_: object, **__: object) -> None:
        raise AssertionError("the start went on")

    monkeypatch.setattr(module, "create_engine", too_far)
    monkeypatch.setattr(module, "RateLimits", too_far)
    ctx = {"settings": make_settings(openai_live=True), "redis": None}
    with pytest.raises(ValueError, match="OPENAI_LIVE=true needs OPENAI_API_KEY"):
        await module.startup(ctx)
    await module.shutdown(ctx)


async def test_it_can_be_closed() -> None:
    provider = Server().provider()
    await provider.answer(REQUEST)
    await provider.aclose()
    with pytest.raises(Exception):  # noqa: B017, PT011 - whatever httpx2 says
        await provider.answer(REQUEST)
