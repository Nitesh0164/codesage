"""The provider that asks OpenAI. The only module that imports its SDK.

It keeps the rules of ``providers.py``. What the SDK would do by itself, and what is
set against it:

- It repeats a failed request twice. ``max_retries=0``: never.
- It follows redirects. Our HTTP client does not.
- It reads environment variables: another address, an organisation, a project, any
  header at all (``OPENAI_CUSTOM_HEADERS``), proxies. One of them could send the
  code of our users somewhere else. So the address is passed in, the HTTP client
  ignores the environment, and ``_own_headers`` replaces ALL headers right before
  the request leaves.
- Without a service tier the settings of the project decide, and with them the
  price. ``default`` is the tier our price table is about. If the answer names
  another one, the cost is unknown: its usage is reported as unreadable, and the
  budget charges the call in full and stops everything.

The answer is read as plain JSON, not through the SDK's classes: those do not check
anything, and an earlier answer has to go back exactly as it came.
"""

import json
import logging
import re
from typing import Any, cast

import httpx2
from openai import APIStatusError, AsyncOpenAI
from pydantic import SecretStr

from app.core.config import Settings
from app.llm.providers import Provider, ProviderHttpError
from app.llm.types import ProviderAnswer, ProviderRequest, ReportedUsage, ToolCall
from app.llm.wire import input_items, output_format, tool_definition

BASE_URL = "https://api.openai.com/v1"

# The answer comes in one piece when it is finished, so ``read`` is the time the
# model may think. It is less than the time the client gives a whole call.
TIMEOUT = httpx2.Timeout(connect=10, write=20, read=100, pool=10)
# No waiting for a free connection, which would end as a timeout and be charged.
# No connection is kept either: one that OpenAI just closed would fail the next
# request at a moment when nobody can tell whether it arrived.
_LIMITS = httpx2.Limits(max_connections=None, max_keepalive_connections=0)

# The SDK looks for this one on the request when the answer is there.
_RAW_RESPONSE = "x-stainless-raw-response"
_KEY = re.compile(r"[\x21-\x7e]+")
# They log addresses, and who knows what in their next version.
_LOGGERS = ("openai", "httpx2", "httpcore2")

# Something about the cost is not as agreed. No number is better than a wrong one.
_UNREADABLE = ReportedUsage(None, None, None, None)


class OpenAIProvider:
    def __init__(
        self,
        api_key: SecretStr,
        *,
        base_url: str = BASE_URL,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """``base_url`` and ``transport`` are for tests only."""
        key = api_key.get_secret_value()
        if not _KEY.fullmatch(key):
            # Would fail after the dispatch, every time. The key is not quoted.
            raise ValueError("the OpenAI API key is empty or malformed")
        for name in _LOGGERS:
            # Also undoes OPENAI_LOG=debug, which the SDK reads when imported.
            logging.getLogger(name).setLevel(logging.WARNING)

        async def own_headers(request: httpx2.Request) -> None:
            _own_headers(request, key)

        self._client = AsyncOpenAI(
            api_key=key,
            base_url=base_url,
            max_retries=0,
            timeout=TIMEOUT,
            http_client=httpx2.AsyncClient(
                timeout=TIMEOUT,
                limits=_LIMITS,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
                event_hooks={"request": [own_headers]},
            ),
        )

    async def aclose(self) -> None:
        await self._client.close()

    async def answer(self, request: ProviderRequest) -> ProviderAnswer:
        options: dict[str, Any] = {}
        if request.tools:
            options["tools"] = [tool_definition(tool) for tool in request.tools]
            # One after the other: each step stays small enough to be measured.
            options["parallel_tool_calls"] = False
        if request.output is not None:
            options["text"] = {"format": output_format(request.output)}
        status: int | None = None
        try:
            response = await self._client.responses.with_raw_response.create(
                model=request.model,
                instructions=request.instructions,
                input=cast(Any, input_items(request)),
                reasoning={"effort": request.reasoning_effort},
                max_output_tokens=request.max_output_tokens,
                # Nothing is kept at OpenAI. So the reasoning has to come back to
                # us, encrypted, or the next step would start without it.
                store=False,
                include=["reasoning.encrypted_content"],
                service_tier="default",
                prompt_cache_options={"ttl": "30m"},
                truncation="disabled",
                background=False,
                stream=False,
                **options,
            )
        except APIStatusError as error:
            status = error.status_code
        if status is not None:
            # Out here the error of the SDK, which holds the request and the
            # answer, is not even the context of ours.
            raise ProviderHttpError(status)
        return _read_answer(response.http_response.content)


def build_live_provider(settings: Settings) -> Provider | None:
    """None unless real calls are switched on. Then the client refuses every real call.
    The switch in the database is asked for every call.

    Called when a worker starts. If real calls are on and it has no key, it does not
    start, so it never takes a review that it could not do. This is asked here and not
    in the settings: the API shows that real calls are on, and has no key."""
    if settings.openai_live is not True:
        return None
    key = settings.openai_api_key
    if key is None:
        raise ValueError("OPENAI_LIVE=true needs OPENAI_API_KEY, which is not set")
    return OpenAIProvider(key)


def _own_headers(request: httpx2.Request, key: str) -> None:
    """Everything the SDK or the environment put there is thrown away."""
    old = request.headers
    headers = {
        "Host": request.url.netloc.decode("ascii"),
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
        "User-Agent": "CodeSage",
    }
    for name in ("Content-Length", _RAW_RESPONSE):
        if name in old:
            headers[name] = old[name]
    request.headers = httpx2.Headers(headers)


# --- The answer ---------------------------------------------------------------------


def _read_answer(body: bytes) -> ProviderAnswer:
    """Never fails: it was sent and answered, so the usage must not get lost.

    An answer without text and without tool calls is what the client calls
    unusable: a refusal, a filtered or failed answer, or something unreadable."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return _unusable(None)
    usage = _usage(data)
    status = data.get("status")
    details = data.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    truncated = status == "incomplete" and reason == "max_output_tokens"
    if status != "completed" and not truncated:
        return _unusable(usage)
    output = data.get("output")
    if not isinstance(output, list) or not all(isinstance(i, dict) for i in output):
        return _unusable(usage)
    text = _text(output)
    calls = _tool_calls(output)
    if text is None or calls is None:
        return _unusable(usage)
    if truncated:
        return ProviderAnswer(text=text, truncated=True, usage=usage)
    return ProviderAnswer(
        text=text,
        truncated=False,
        usage=usage,
        tool_calls=calls,
        items=_items(output) if calls else None,
    )


def _unusable(usage: ReportedUsage | None) -> ProviderAnswer:
    return ProviderAnswer(text="", truncated=False, usage=usage)


def _usage(data: dict[str, Any]) -> ReportedUsage | None:
    """A number that is missing stays None. The client does not accept that, and
    that is right: without the details the cost is not known."""
    usage = data.get("usage")
    if usage is None:
        return None
    if not isinstance(usage, dict) or data.get("service_tier") not in (None, "default"):
        return _UNREADABLE
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        details = {}
    by_age = details.get("cache_write_tokens_details")
    if isinstance(by_age, dict) and by_age.get("ttl_12h_tokens") not in (None, 0):
        # Written for twelve hours, which has another price.
        return _UNREADABLE
    return ReportedUsage(
        input_tokens=usage.get("input_tokens"),
        cached_input_tokens=details.get("cached_tokens"),
        cache_write_tokens=details.get("cache_write_tokens"),
        output_tokens=usage.get("output_tokens"),
    )


def _text(output: list[dict[str, Any]]) -> str | None:
    """None if the model refused, or if it is not text."""
    texts: list[str] = []
    for item in output:
        if item.get("type") != "message":
            continue
        parts = item.get("content")
        if not isinstance(parts, list):
            return None
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                return None
            if not isinstance(part.get("text"), str):
                return None
            # Remarks on the way to the answer. They would break its JSON.
            if item.get("phase") != "commentary":
                texts.append(part["text"])
    return "".join(texts)


def _tool_calls(output: list[dict[str, Any]]) -> tuple[ToolCall, ...] | None:
    """None if one of them cannot be answered."""
    calls: list[ToolCall] = []
    for item in output:
        if item.get("type") != "function_call":
            continue
        call_id, name = item.get("call_id"), item.get("name")
        arguments = item.get("arguments")
        if not (
            isinstance(call_id, str)
            and isinstance(name, str)
            and isinstance(arguments, str)
        ):
            return None
        calls.append(ToolCall(call_id, name, arguments))
    if len({call.call_id for call in calls}) != len(calls):
        return None
    return tuple(calls)


def _items(output: list[dict[str, Any]]) -> str | None:
    """None if reasoning came without its content: OpenAI stored nothing, so it could
    not make anything of the item and would refuse the next request."""
    for item in output:
        if item.get("type") == "reasoning" and not item.get("encrypted_content"):
            return None
    return json.dumps(output, ensure_ascii=False)
