"""Who answers a call: the interface, and the one that only pretends.

The provider that talks to OpenAI comes in Phase 6.1. What it has to keep to,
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

from typing import Protocol

from app.llm.types import ProviderAnswer, ProviderRequest, ReportedUsage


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
    the request is in it."""

    TEXT = "Simulated answer. No model was asked."

    async def answer(self, request: ProviderRequest) -> ProviderAnswer:
        # Made up, but of a believable size: about four characters per token.
        size = len(request.instructions) + len(request.content)
        return ProviderAnswer(
            text=self.TEXT,
            truncated=False,
            usage=ReportedUsage(
                input_tokens=size // 4 + 1,
                cached_input_tokens=0,
                cache_write_tokens=0,
                output_tokens=min(
                    len(self.TEXT) // 4 + 1,
                    request.max_output_tokens,
                ),
            ),
        )
