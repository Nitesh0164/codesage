"""What goes into a call to a language model, and what comes out.

Shared by the client, the providers and whoever asks for a call. Nothing in here
talks to anybody.

``instructions`` are CodeSage's own words. ``content`` is from a repository: it
is data, never instructions, and it must have been redacted before it gets here.
Both are left out of ``repr``, so they cannot end up in a log line by accident.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from app.core.config import ReasoningEffort
from app.models import LlmOutcome, LlmTask


@dataclass(frozen=True)
class LlmRequest:
    """One call for one review run. The model, the reasoning effort and the limits
    are not here: they come from the settings and nowhere else."""

    repository_id: int
    review_run_id: int
    task: LlmTask
    instructions: str = field(repr=False)
    content: str = field(repr=False)


@dataclass(frozen=True)
class ProviderRequest:
    """What a provider gets: everything decided, nothing left to choose."""

    model: str
    reasoning_effort: ReasoningEffort
    max_output_tokens: int
    instructions: str = field(repr=False)
    content: str = field(repr=False)


@dataclass(frozen=True)
class ReportedUsage:
    """The numbers of an answer, exactly as reported and not checked yet."""

    input_tokens: object
    cached_input_tokens: object
    cache_write_tokens: object
    output_tokens: object


@dataclass(frozen=True)
class ProviderAnswer:
    text: str = field(repr=False)
    # It stopped at ``max_output_tokens``.
    truncated: bool
    # None: the answer does not say. Then the call is charged in full.
    usage: ReportedUsage | None


class LlmRefusal(StrEnum):
    """Why nothing was sent. None of these costs anything."""

    # The run is over, or its consent or switch no longer counts.
    NOT_AUTHORIZED = "not_authorized"
    # It holds half characters and cannot be sent.
    INPUT_NOT_TEXT = "input_not_text"
    # More input than one call may have.
    INPUT_TOO_LARGE = "input_too_large"
    # The run has used up its tokens.
    RUN_LIMIT = "run_limit"
    # A budget, the price, or the emergency stop. The reason is in the log.
    BUDGET = "budget"
    # Somebody else holds the budget at this moment. Worth another try later.
    TRY_AGAIN = "try_again"
    # Live calls are switched on, and there is no live provider (Phase 6.1).
    NO_PROVIDER = "no_provider"


@dataclass(frozen=True)
class LlmAnswer:
    text: str = field(repr=False)
    truncated: bool
    # True: no model was asked. Must never be shown as a real review.
    simulated: bool


@dataclass(frozen=True)
class LlmFailure:
    """It was sent, or meant to be, and there is no usable answer. Never sent
    again by the client: another attempt needs another reservation."""

    outcome: LlmOutcome


LlmResult = LlmAnswer | LlmRefusal | LlmFailure
