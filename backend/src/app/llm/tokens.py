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
"""

# Two messages with their marks. About ten in practice.
MESSAGE_OVERHEAD = 50
# For what nobody told us about.
SAFETY_MARGIN = 150


def max_input_tokens(instructions: str, content: str) -> int:
    """The most tokens this input can be counted as."""
    return _bytes(instructions) + _bytes(content) + MESSAGE_OVERHEAD + SAFETY_MARGIN


def is_sendable(text: str) -> bool:
    """False if it holds half a character (a lone surrogate, which JSON allows).
    No such text can be sent as UTF-8."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _bytes(text: str) -> int:
    # surrogatepass: half a character (broken input) is counted, not an error.
    return len(text.encode("utf-8", "surrogatepass"))
