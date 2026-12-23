"""The current time, as something that can be replaced in tests.

Code that needs "now" takes a ``Clock`` instead of calling ``datetime.now``
itself, so a test can hand in a fixed or a moving time without waiting.
"""

from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Now, with the UTC time zone attached (never a naive datetime)."""
    return datetime.now(UTC)
