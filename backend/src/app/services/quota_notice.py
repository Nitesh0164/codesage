"""The comment that tells a pull request why it was not reviewed.

    1. ask whether the comment is wanted        (one transaction)
    2. get a token for this one repository      (GitHub)
    3. ask again, and claim the comment         (one transaction, committed)
    4. post it                                  (GitHub, once)

**Rather no comment than two.** The claim is committed before the request, and
nothing takes it back: after a timeout or an error nobody knows whether the
comment is there. A pull request gets at most one per UTC day, however often
somebody pushes to it.

Step 2 can take seconds, and consent can be withdrawn in between. So the
authorization is asked for again right before the comment is posted. If step 2
fails nothing was claimed, and the next blocked push may try.

The text is fixed words and a date. It names nobody, quotes nothing and
says nothing about money.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.github.app_auth import GitHubAppAuth
from app.github.comments import GitHubComments, comment_scope
from app.github.errors import GitHubAppAuthenticationError, GitHubAppError
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.review_intake import (
    NoticeTarget,
    claim_notice,
    notice_target,
    start_of_day,
    start_of_next_month,
    take_notice_turn,
)
from app.services.review_quota import (
    QuotaDefaults,
    QuotaExhausted,
    quota_exhausted,
)

log = structlog.get_logger(__name__)

NOTICE = SystemContext("quota_notice")

_NOT_ANALYSED = (
    "CodeSage did not review this pull request: this account has used all of "
    "its reviews for {period}. Nothing in this pull request was analysed.\n\n"
    "Reviews are available again from {moment} (UTC). The next push to this "
    "pull request after that can be reviewed."
)
_NO_REVIEWS = (
    "CodeSage did not review this pull request: reviews are not available for "
    "this account at the moment. Nothing in this pull request was analysed."
)
# Not strftime("%B"): that depends on the language of the server.
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


class NoticeOutcome(StrEnum):
    POSTED = "posted"
    # No blocked run, or what allowed it does not hold any more.
    NOT_ALLOWED = "not_allowed"
    # There are reviews again. The comment would be out of date.
    NOT_NEEDED = "not_needed"
    # This run or this pull request had its comment.
    ALREADY_CLAIMED = "already_claimed"
    # Nothing was claimed and nothing posted.
    NO_TOKEN = "no_token"  # noqa: S105 - a word for the log
    # Claimed, and perhaps posted. Not tried again.
    UNCERTAIN = "uncertain"


def notice_text(exhausted: QuotaExhausted, now: datetime) -> str:
    if exhausted is QuotaExhausted.NO_REVIEWS:
        return _NO_REVIEWS
    if exhausted is QuotaExhausted.MONTH:
        again = start_of_next_month(now)
    else:
        again = start_of_day(now) + timedelta(days=1)
    return _NOT_ANALYSED.format(
        period="this month" if exhausted is QuotaExhausted.MONTH else "today",
        moment=f"{again.day} {_MONTHS[again.month - 1]} {again.year}, 00:00",
    )


class QuotaNotice:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        auth: GitHubAppAuth,
        comments: GitHubComments,
        defaults: QuotaDefaults,
        text_version: str,
    ) -> None:
        self._sessions = session_factory
        self._auth = auth
        self._comments = comments
        self._defaults = defaults
        # The only version for which a consent counts.
        self._text_version = text_version

    async def post(self, run_id: int) -> NoticeOutcome:
        """Post the comment about this run, if it is (still) wanted."""
        outcome = await self._post(run_id)
        log.info("quota_notice", review_run_id=run_id, outcome=outcome.value)
        return outcome

    async def _post(self, run_id: int) -> NoticeOutcome:
        async with self._sessions() as session, session.begin():
            wanted = await self._wanted(session, run_id)
        if isinstance(wanted, NoticeOutcome):
            return wanted
        target, _ = wanted

        try:
            token = await self._auth.get_installation_token(
                target.github_installation_id,
                comment_scope(target.github_repository_id),
            )
        except GitHubAppError as exc:
            _log_failure(run_id, "token", exc)
            return NoticeOutcome.NO_TOKEN

        async with self._sessions() as session, session.begin():
            # The turn first: whoever had it before may have taken a while.
            await take_notice_turn(session, NOTICE, target)
            wanted = await self._wanted(session, run_id)
            if isinstance(wanted, NoticeOutcome):
                return wanted
            current, body = wanted
            if current != target:
                # Another place than the token is for.
                return NoticeOutcome.NOT_ALLOWED
            now = await database_now(session, NOTICE)
            if not await claim_notice(session, NOTICE, current, now=now):
                return NoticeOutcome.ALREADY_CLAIMED

        try:
            await self._comments.create_comment(
                token,
                github_repository_id=target.github_repository_id,
                pull_request_number=target.pull_request_number,
                body=body,
            )
        except GitHubAppError as exc:
            _log_failure(run_id, "comment", exc)
            if isinstance(exc, GitHubAppAuthenticationError):
                # Revoked before its time. Nobody else should be given it.
                await self._auth.invalidate_installation(target.github_installation_id)
            return NoticeOutcome.UNCERTAIN
        return NoticeOutcome.POSTED

    async def _wanted(
        self, session: AsyncSession, run_id: int
    ) -> tuple[NoticeTarget, str] | NoticeOutcome:
        target = await notice_target(
            session, NOTICE, run_id, current_version=self._text_version
        )
        if target is None:
            return NoticeOutcome.NOT_ALLOWED
        now = (await database_now(session, NOTICE)).astimezone(UTC)
        exhausted = await quota_exhausted(
            session, NOTICE, target.github_account_id, defaults=self._defaults, now=now
        )
        if exhausted is None:
            return NoticeOutcome.NOT_NEEDED
        return target, notice_text(exhausted, now)


def _log_failure(run_id: int, step: str, exc: GitHubAppError) -> None:
    # Our own error: its type and at most a status. No text of GitHub's.
    log.warning(
        "quota_notice_failed",
        review_run_id=run_id,
        step=step,
        error_type=type(exc).__name__,
        http_status=getattr(exc, "status_code", None),
    )
