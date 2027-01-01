"""Who answers a call: the interface, and the one that only pretends.

The one that talks to OpenAI is in ``openai_provider.py``. What it has to keep to,
because the budget relies on it:

- ONE request per ``answer``. No retries and no redirects, also not those of the
  SDK: a second request would be one nobody reserved money for.
- What the price assumes: standard service tier, no long-lived cache writes, no
  regional processing.
- An HTTP status other than 2xx becomes ``ProviderHttpError``, raised ``from
  None``: the error of a library may quote what was sent.
- An error of the connection is passed on as it is, or as the ``__cause__`` of
  another one. Only then can it be proved that the request never left.
"""

import json
from collections.abc import Iterable
from typing import Protocol

from app.llm.types import ProviderAnswer, ProviderRequest, ReportedUsage, ToolCall


class ProviderHttpError(Exception):
    """An answer with a status other than 2xx. Carries the number, nothing else."""

    def __init__(self, http_status: int) -> None:
        # What the usage ledger can store.
        if type(http_status) is not int or not 100 <= http_status <= 599:
            raise ValueError("not an HTTP status")
        super().__init__(http_status)
        self.http_status = http_status


class Provider(Protocol):
    async def answer(self, request: ProviderRequest) -> ProviderAnswer: ...


class FakeProvider:
    """Answers without asking anybody. The same answer every time, and nothing of
    the request is in it.

    For tests and demos it takes a ``script``: one entry per call, a text or the
    tool calls of one answer. When the script is over, it gives its usual answer.
    """

    TEXT = "Simulated answer. No model was asked."

    def __init__(self, script: Iterable[str | tuple[ToolCall, ...]] = ()) -> None:
        self._script = iter(tuple(script))

    async def answer(self, request: ProviderRequest) -> ProviderAnswer:
        step = next(self._script, self.TEXT)
        text, calls = (step, ()) if isinstance(step, str) else ("", step)
        written = len(text) + sum(len(c.name) + len(c.arguments) for c in calls)
        # Made up, but of a believable size: about four characters per token.
        size = len(request.instructions) + len(request.content)
        return ProviderAnswer(
            text=text,
            truncated=False,
            usage=ReportedUsage(
                input_tokens=size // 4 + 1,
                cached_input_tokens=0,
                cache_write_tokens=0,
                output_tokens=min(
                    written // 4 + 1,
                    request.max_output_tokens,
                ),
            ),
            tool_calls=calls,
            items=json.dumps([call.call_id for call in calls]) if calls else None,
        )
