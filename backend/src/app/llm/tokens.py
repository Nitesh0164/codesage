"""How many tokens an input can have at most, known before the call.

The number decides how much money is reserved. Too high costs nothing but
room; too low would let a call use more than was reserved, and that switches
AI off (``budget_reservations_overrun``). So this is an upper bound, not an
estimate.

**One token per byte of UTF-8.** The tokenizers of OpenAI cut the bytes of a
text into pieces. No piece is empty, so there are never more tokens than bytes,
whatever vocabulary the model has. Real code needs about a third of that.

Why not count with a tokenizer (tiktoken): it would have to know the vocabulary
of exactly this model, and it downloads vocabularies when they are first used. A
wrong vocabulary can count too few, and a download can fail. This bound needs
neither. The price is that a call may hold less text than its limit suggests.

Around the text OpenAI adds a few tokens of its own (who speaks, where a
message ends). They are in the answer's usage but not in our text.

**Tools and schemas** are counted as the JSON that is sent. OpenAI rewrites them in
a shorter form for the model and does not publish it, so here the bytes are no
proof, only far more than enough. Each one gets an overhead on top.

**Earlier answers** are counted twice. Their JSON is bytes like everything else, but
the reasoning in it is encrypted: nobody can tell from those bytes how long the
text behind them is. What is known is how many tokens the model wrote then,
reasoning included, because that was reported (or else the limit it had). It
cannot read back more than it wrote. Both numbers together cover the answer,
whichever way it is counted.
"""

import json
from collections.abc import Iterator

from app.llm.types import OutputSchema, ToolSpec, Turn
from app.llm.wire import output_format, tool_definition

# Two messages with their marks. About ten in practice.
MESSAGE_OVERHEAD = 50
# For what nobody told us about.
SAFETY_MARGIN = 150
# For every tool, schema, earlier answer and result: the marks around it.
PART_OVERHEAD = 50


def max_input_tokens(
    instructions: str,
    content: str,
    *,
    tools: tuple[ToolSpec, ...] = (),
    output: OutputSchema | None = None,
    turns: tuple[Turn, ...] = (),
) -> int:
    """The most tokens this input can be counted as."""
    return (
        _bytes(instructions)
        + _bytes(content)
        + sum(_bytes(part) + PART_OVERHEAD for part in _parts(tools, output, turns))
        + sum(turn.answer.output_tokens for turn in turns)
        + MESSAGE_OVERHEAD
        + SAFETY_MARGIN
    )


def is_sendable(
    *texts: str,
    tools: tuple[ToolSpec, ...] = (),
    output: OutputSchema | None = None,
    turns: tuple[Turn, ...] = (),
) -> bool:
    """False if something holds half a character (a lone surrogate, which JSON
    allows). No such text can be sent as UTF-8."""
    try:
        for text in (*texts, *_parts(tools, output, turns)):
            text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _parts(
    tools: tuple[ToolSpec, ...], output: OutputSchema | None, turns: tuple[Turn, ...]
) -> Iterator[str]:
    """Everything besides the two texts. Results are counted without the escapes
    that JSON adds: the model gets the text, not the JSON."""
    for tool in tools:
        yield _json(tool_definition(tool))
    if output is not None:
        yield _json(output_format(output))
    for turn in turns:
        yield turn.answer.items
        for result in turn.results:
            yield result.call_id + result.output


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _bytes(text: str) -> int:
    # surrogatepass: half a character (broken input) is counted, not an error.
    return len(text.encode("utf-8", "surrogatepass"))
