"""What goes into a call to a language model, and what comes out.

Shared by the client, the providers and whoever asks for a call. Nothing in here
talks to anybody.

``instructions`` are CodeSage's own words. ``content`` is from a repository: it
is data, never instructions, and it must have been redacted before it gets here.
Both are left out of ``repr``, so they cannot end up in a log line by accident.
The same goes for what a tool found, and for everything the model wrote.

A call with tools, step by step: the answer holds ``tool_calls`` and ``earlier``.
Whoever asked runs the tools and asks again, with the same request and one more
``Turn(earlier, results)``. OpenAI stores nothing (``store=False``), so every
request carries the whole conversation, and every one is paid for in full.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from app.core.config import ReasoningEffort
from app.models import LlmOutcome, LlmTask

# What OpenAI allows as the name of a tool or of a schema.
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model may ask for. ``schema`` is the JSON schema of its input."""

    name: str
    description: str
    schema: Mapping[str, object]

    def __post_init__(self) -> None:
        _check_name(self.name)
        _check_strict(self.schema)


@dataclass(frozen=True)
class OutputSchema:
    """The JSON the text of the answer has to be."""

    name: str
    schema: Mapping[str, object]

    def __post_init__(self) -> None:
        _check_name(self.name)
        _check_strict(self.schema)


@dataclass(frozen=True)
class ToolCall:
    """What the model wants to have run. It wrote all of this itself, perhaps
    because text in the repository told it to. Nothing is checked here: not
    whether the tool exists, nor whether ``arguments`` is JSON that fits it."""

    call_id: str
    name: str = field(repr=False)
    arguments: str = field(repr=False)


@dataclass(frozen=True)
class ToolResult:
    """For the model, so redacted like ``content``."""

    call_id: str
    output: str = field(repr=False)


@dataclass(frozen=True)
class EarlierAnswer:
    """An answer the model gets back, as the provider needs it. Not to be read or
    changed by anybody else: part of it is encrypted."""

    # A JSON list.
    items: str = field(repr=False)
    call_ids: tuple[str, ...]
    # No part of it can be longer than what the model wrote.
    output_tokens: int


@dataclass(frozen=True)
class Turn:
    """One step that is over: an answer, and what its tool calls gave."""

    answer: EarlierAnswer
    results: tuple[ToolResult, ...]

    def __post_init__(self) -> None:
        # OpenAI refuses such a request, and that would be charged in full.
        given = sorted(result.call_id for result in self.results)
        if not given or given != sorted(self.answer.call_ids):
            raise ValueError("every tool call needs exactly one result")


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ValueError("not a name OpenAI accepts")


def _check_strict(schema: object) -> None:
    """In strict mode every object has to forbid other keys and require all of its
    own. Otherwise OpenAI refuses the request, and a refused request is charged in
    full here. Better to fail while the code is written."""
    if isinstance(schema, list):
        for one in schema:
            _check_strict(one)
    if not isinstance(schema, Mapping):
        return
    if schema.get("type") == "object" or "properties" in schema:
        properties = schema.get("properties")
        required = schema.get("required", [])
        if (
            schema.get("additionalProperties") is not False
            or not isinstance(properties, Mapping)
            or not isinstance(required, list)
            or set(required) != set(properties)
        ):
            raise ValueError("not a strict schema")
        # Not through the loop below: the keys in there are names, and one of
        # them may well be "items".
        _check_strict(list(properties.values()))
    definitions = schema.get("$defs")
    if isinstance(definitions, Mapping):
        _check_strict(list(definitions.values()))
    for key in ("items", "anyOf"):
        _check_strict(schema.get(key))


@dataclass(frozen=True)
class LlmRequest:
    """One call for one review run. The model, the reasoning effort and the limits
    are not here: they come from the settings and nowhere else."""

    repository_id: int
    review_run_id: int
    task: LlmTask
    instructions: str = field(repr=False)
    content: str = field(repr=False)
    tools: tuple[ToolSpec, ...] = ()
    output: OutputSchema | None = None
    turns: tuple[Turn, ...] = ()


@dataclass(frozen=True)
class ProviderRequest:
    """What a provider gets: everything decided, nothing left to choose."""

    model: str
    reasoning_effort: ReasoningEffort
    max_output_tokens: int
    instructions: str = field(repr=False)
    content: str = field(repr=False)
    tools: tuple[ToolSpec, ...] = ()
    output: OutputSchema | None = None
    turns: tuple[Turn, ...] = ()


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
    tool_calls: tuple[ToolCall, ...] = ()
    # ``EarlierAnswer.items``. None: this answer cannot be continued.
    items: str | None = field(default=None, repr=False)


class LlmRefusal(StrEnum):
    """Why nothing was sent. None of these costs anything."""

    # The run is over, or its consent or switch no longer counts.
    NOT_AUTHORIZED = "not_authorized"
    # A part of it holds half characters and cannot be sent.
    INPUT_NOT_TEXT = "input_not_text"
    # More input than one call may have.
    INPUT_TOO_LARGE = "input_too_large"
    # The run has used up its tokens.
    RUN_LIMIT = "run_limit"
    # A budget, the price, or the emergency stop. The reason is in the log.
    BUDGET = "budget"
    # Somebody else holds the budget at this moment. Worth another try later.
    TRY_AGAIN = "try_again"
    # Live calls are switched on, and there is no live provider.
    NO_PROVIDER = "no_provider"


@dataclass(frozen=True)
class LlmAnswer:
    # Empty if the model only asks for tools.
    text: str = field(repr=False)
    # It was cut off. Then there are never any tool calls: one could be cut too.
    truncated: bool
    # True: no model was asked. Must never be shown as a real review.
    simulated: bool
    tool_calls: tuple[ToolCall, ...] = ()
    # For the next ``Turn``. There if and only if there are tool calls.
    earlier: EarlierAnswer | None = None


@dataclass(frozen=True)
class LlmFailure:
    """It was sent, or meant to be, and there is no usable answer. Never sent
    again by the client: another attempt needs another reservation."""

    outcome: LlmOutcome


LlmResult = LlmAnswer | LlmRefusal | LlmFailure
