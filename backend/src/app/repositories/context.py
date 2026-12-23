"""On whose behalf does a query run?

Every function of the data-access layer takes a user or a ``SystemContext``
as an argument. Code that is not acting for a signed-in user (a webhook job,
a maintenance command) has to say so explicitly and give a reason, so
"forgot to check who is asking" cannot happen silently.

Users arrive in Phase 2; until then every caller is a system caller.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SystemContext:
    """The system itself is acting. ``reason`` names the code path."""

    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("a SystemContext needs a reason")
