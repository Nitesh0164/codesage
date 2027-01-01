"""repositories: when we last heard whether it is public

Revision: 0019
Follows: 0018

``visibility_github_at`` and ``visibility_received_at``, the clock of ``private``: a
"privatized" that arrives after a newer "publicized" must not count. Rows from before
have none, and then the clock of the access events decides alone.

Downgrade drops the two columns. Nothing is approved by that: events only take
approvals away, and before a run GitHub is asked.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | None = None
depends_on: str | None = None

_COLUMNS = ("visibility_github_at", "visibility_received_at")
_CHECK = "ck_repositories_visibility_clock_is_complete"


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "repositories",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )
    op.create_check_constraint(
        op.f(_CHECK),
        "repositories",
        "(visibility_github_at IS NULL) = (visibility_received_at IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(op.f(_CHECK), "repositories", type_="check")
    for name in reversed(_COLUMNS):
        op.drop_column("repositories", name)
