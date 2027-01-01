"""Shows a finished review on GitHub: the check, the summary, the comments.

In this order, because each step tells the next one who we are: GitHub's answer to the
check names our App, the summary names the user it made for the App, and only comments
of this user count as "already said".

**The run is still under way while this happens**, so the question ``may_process_run``
still has an answer: a consent that is withdrawn now, or a newer push, stops it between
two requests.

**Nothing simulated is published.** Who calls this says nothing about it; the usage
ledger is asked, which only knows what really happened.

**Nothing is tried again.** If a step fails, the run ends as ``not_published``. The
findings are stored, and the next push publishes again; what is on GitHub by then is
recognised by its fingerprint and not said twice.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypedDict

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.github.app_auth import GitHubAppAuth
from app.github.errors import InstallationAccessDeniedError
from app.github.pulls import StillAllowed
from app.github.reviews import GitHubReviews, check_scope, review_scope
from app.github.tokens import InstallationToken
from app.repositories.context import SystemContext
from app.repositories.findings import NewFinding, known_fingerprints
from app.repositories.run_processing import RunTarget
from app.repositories.usage_ledger import a_model_answered
from app.review.render import (
    Marked,
    Overview,
    Review,
    render_check,
    render_review,
    render_summary,
)

log = structlog.get_logger(__name__)

PUBLISH = SystemContext("publisher")

_UNPROCESSABLE = 422


@dataclass(frozen=True)
class Reviewed:
    """What a review came to."""

    head_sha: str
    findings: tuple[NewFinding, ...]
    # Left out because there were too many.
    hidden: int
    files_reviewed: int
    files_left_out: int
    # Changed files that are never looked at: no Python, generated, secret, ...
    files_skipped: int
    # False: something was not looked at, or a result got lost. Then the check is
    # never green.
    complete: bool
    # By path, where GitHub accepts a comment.
    commentable: Mapping[str, frozenset[int]] = field(repr=False)


class Publisher:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        auth: GitHubAppAuth,
        reviews: GitHubReviews,
    ) -> None:
        self._sessions = session_factory
        self._auth = auth
        self._reviews = reviews

    async def publish(
        self, target: RunTarget, reviewed: Reviewed, still_allowed: StillAllowed
    ) -> None:
        """Every error of ``GitHubAppError`` means: not, or not completely."""
        async with self._sessions() as session:
            real = await a_model_answered(session, PUBLISH, target.run_id)
            known = await known_fingerprints(
                session,
                PUBLISH,
                repository_id=target.repository_id,
                installation_id=target.installation_id,
                pull_request_number=target.pull_request_number,
            )
        overview = Overview(
            commit_sha=reviewed.head_sha,
            findings=tuple(new.finding for new in reviewed.findings),
            reviewed_files=reviewed.files_reviewed,
            skipped_files=reviewed.files_skipped + reviewed.files_left_out,
            hidden_findings=reviewed.hidden,
            complete=reviewed.complete,
        )
        # Before the first request: if something cannot be shown, nothing is.
        check = render_check(overview, simulated=not real)
        summary = render_summary(overview, simulated=not real)

        repository = target.github_repository_id
        token = await self._auth.get_installation_token(
            target.github_installation_id, check_scope(repository)
        )
        own = await self._reviews.create_check(
            token,
            github_repository_id=repository,
            commit_sha=reviewed.head_sha,
            result=check,
            still_allowed=still_allowed,
        )
        token = await self._auth.get_installation_token(
            target.github_installation_id, review_scope(repository)
        )
        where: _Where = {
            "github_repository_id": repository,
            "number": target.pull_request_number,
        }
        ours = await self._reviews.put_summary(
            token,
            **where,
            app_id=own.app_id,
            body=summary,
            still_allowed=still_allowed,
        )
        shown = await self._reviews.shown_fingerprints(
            token,
            **where,
            bot_user_id=ours.bot_user_id,
            still_allowed=still_allowed,
        )
        review = render_review(
            [Marked(new.finding, new.fingerprint) for new in reviewed.findings],
            simulated=not real,
            commit_sha=reviewed.head_sha,
            commentable=reviewed.commentable,
            already_shown=known | shown.fingerprints,
        )
        comments = 0
        if review is not None and await self._comment(
            token, where, review, still_allowed
        ):
            comments = len(review.comments)
        log.info(
            "review_published",
            review_run_id=target.run_id,
            findings=len(reviewed.findings),
            comments=comments,
            all_earlier_comments_read=shown.complete,
        )

    async def _comment(
        self,
        token: InstallationToken,
        where: "_Where",
        review: Review,
        still_allowed: StillAllowed,
    ) -> bool:
        try:
            await self._reviews.create_review(
                token, **where, review=review, still_allowed=still_allowed
            )
        except InstallationAccessDeniedError as error:
            # GitHub does not accept one of the lines, and then none of the comments.
            # Nothing was published, and the summary already names every finding.
            if error.status_code != _UNPROCESSABLE:
                raise
            refused = True
        else:
            refused = False
        if refused:
            log.warning("review_comments_refused", comments=len(review.comments))
        return not refused


class _Where(TypedDict):
    github_repository_id: int
    number: int
