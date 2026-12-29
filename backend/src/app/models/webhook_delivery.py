"""One row per webhook delivery that CodeSage accepted.

GitHub gives every delivery an id and uses the same id when it sends the
delivery again. This table is the durable memory of those ids:

- the unique ``delivery_id`` is what makes a second arrival a duplicate
- ``status`` says where the delivery stands: waiting, done or given up
- ``payload`` holds the request body only while the delivery waits

The payload can contain private repository data, so it stays as short as
possible. A CHECK constraint makes "finished, but the payload is still
here" impossible to store, whatever the code does.

The authorization snapshot
--------------------------
A pull request event may be reviewed only if that was allowed when it
arrived. "When it arrived" is not reconstructed later from timestamps: the
INSERT that records the delivery also reads, in the same statement, which
consent counts for the repository and which switching on of its reviews is
in effect, and stores the two numbers. It sees committed data only. A
trigger (migration ``0010``) refuses every later change of them, so a retry
and a redelivery are judged by the first arrival.

The snapshot is not a permission. It says which consent has to be there
still when the event is processed (``app.repositories.reviews``).
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DeliveryStatus(StrEnum):
    # Waiting for a worker (also between two attempts).
    QUEUED = "queued"
    # A handler ran and its changes are committed. `result` says what it did.
    PROCESSED = "processed"
    # Given up: every attempt failed, or nobody processed it in time.
    DEAD = "dead"


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'processed', 'dead')", name="status_known"
        ),
        # The payload exists exactly as long as the delivery waits.
        CheckConstraint(
            "(status = 'queued') = (payload IS NOT NULL)",
            name="payload_only_while_queued",
        ),
        CheckConstraint(
            "(status = 'queued') = (next_attempt_at IS NOT NULL)",
            name="due_time_only_while_queued",
        ),
        CheckConstraint(
            "(status = 'queued') = (finished_at IS NULL)",
            name="finished_unless_queued",
        ),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint(
            "char_length(payload_sha256) = 64", name="payload_sha256_length"
        ),
        CheckConstraint(
            "authorized_switch_on_number IS NULL OR authorized_consent_id IS NOT NULL",
            name="no_switch_without_consent",
        ),
        # The worker's sweep asks every minute: "which waiting deliveries
        # are due?". A partial index holds only the waiting rows, so it
        # stays tiny however many finished rows the table has.
        Index(
            "ix_webhook_deliveries_due",
            "next_attempt_at",
            postgresql_where=text("status = 'queued'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # GitHub's id of the delivery (X-GitHub-Delivery). Unique: the database
    # itself decides which of two simultaneous arrivals is the first.
    delivery_id: Mapped[str] = mapped_column(String(64), unique=True)
    event: Mapped[str] = mapped_column(String(64))
    action: Mapped[str | None] = mapped_column(String(64))
    # GitHub's ids as the payload names them. Labels for looking things up,
    # deliberately not foreign keys: the delivery is recorded before any
    # handler has created the installation's row.
    github_installation_id: Mapped[int | None] = mapped_column(BigInteger)
    github_repository_id: Mapped[int | None] = mapped_column(BigInteger)

    status: Mapped[str] = mapped_column(String(16), default=DeliveryStatus.QUEUED.value)
    # What the handler did ("applied", "stale", ...), or why the delivery
    # was given up ("attempts_exhausted", "expired"). A word, never content.
    result: Mapped[str | None] = mapped_column(String(32))
    # How often a worker started on this delivery. Counted when an attempt
    # starts, so an attempt that kills the worker is counted as well.
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # The class name of the last failure, e.g. "ConnectionError". Never the
    # message: a message may quote what the handler was working on.
    error_type: Mapped[str | None] = mapped_column(String(100))

    # The request body, exactly the bytes whose signature was verified.
    # deferred: an ordinary query does not fetch it; the one place that
    # needs it asks for it by name.
    payload: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    # SHA-256 of the body of the FIRST arrival, kept after the payload is
    # gone. A later arrival with the same id but another body is a conflict.
    payload_sha256: Mapped[str] = mapped_column(String(64))
    body_bytes: Mapped[int] = mapped_column(Integer)
    # Refused arrivals that used this id with a different body or event.
    conflict_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    # How often a dead delivery was accepted again after a redelivery.
    requeue_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )

    # When this delivery id reached us for the first time. Never changes: a
    # redelivery keeps it, which lets handlers put events in order.
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The snapshot, for pull request events: the consent that counted at
    # that moment, and the repository's `reviews_switch_on_number` if its
    # reviews were on. NULL = there was none. Not a foreign key: it is a
    # note about the past, and recording an event must not lock a consent.
    authorized_consent_id: Mapped[int | None] = mapped_column(BigInteger)
    authorized_switch_on_number: Mapped[int | None] = mapped_column(Integer)
    # A delivery still waiting at this time is given up and its payload is
    # removed (24 hours after it was queued).
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the next attempt may start. Pushed into the future the moment an
    # attempt starts, so no second worker picks the delivery up meanwhile.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
