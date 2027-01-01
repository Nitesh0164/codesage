"""Writing a comment on a pull request, as the App.

The credential is an installation token for ONE repository with ONE permission
(``comment_scope``). A token that can do more is refused before anything is
sent, so a mistake elsewhere cannot become a request with too much power.

The repository is named by GitHub's id, in the path ``/repositories/{id}``. The
name in our table may be old: after a rename GitHub answers the old name with
a redirect, and a name that became free can belong to somebody else. (GitHub
uses these addresses in its own ``Link`` headers but does not document them. If
they ever went away, the answer would be a 404 and no comment.)

A comment that failed may still have been written: a timeout, a lost
connection and a 5xx all leave that open. Nothing is repeated here.
"""

from typing import Any

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout

from app import __version__
from app.github.client import GITHUB_API_URL, REQUEST_TIMEOUT_SECONDS
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
)
from app.github.rate_limit import (
    RateLimits,
    Refused,
    installation,
    refused_by,
    stop_at_errors,
)
from app.github.tokens import InstallationToken, TokenScope

_CREATED = 201


def comment_scope(github_repository_id: int) -> TokenScope:
    """This repository only, and nothing but its pull requests."""
    return TokenScope.of([github_repository_id], {"pull_requests": "write"})


class GitHubComments:
    def __init__(
        self,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        *,
        limits: RateLimits | None = None,
    ) -> None:
        self._limits = limits or RateLimits()
        self._github = GitHub(
            base_url=GITHUB_API_URL,
            timeout=timeout_seconds,
            user_agent=f"codesage/{__version__}",
            http_cache=False,
            # A repeated request could be a second comment.
            auto_retry=False,
            # The token goes to GitHub's API and nowhere a redirect points.
            follow_redirects=False,
            async_event_hooks={"response": [stop_at_errors]},
        )

    async def create_comment(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        pull_request_number: int,
        body: str,
    ) -> None:
        """Returns if GitHub said that the comment was created. Anything else
        raises one of our errors, and only the status travels with it."""
        if token.scope != comment_scope(github_repository_id):
            raise ValueError("the token is not limited to this comment")
        if type(pull_request_number) is not int or pull_request_number <= 0:
            raise ValueError("not a pull request number")
        # A pull request is an issue to this part of GitHub's API. The comments
        # under /pulls/ are those on a line of the diff.
        path = (
            f"/repositories/{github_repository_id}"
            f"/issues/{pull_request_number}/comments"
        )
        who = installation(token.installation_id)
        await self._limits.ask_first(who)
        error: GitHubAppError | None = None
        refused: Refused | None = None
        try:
            response: Any = await self._github.arequest(
                "POST",
                path,
                json={"body": body},
                headers={"Authorization": f"Bearer {token.token.get_secret_value()}"},
            )
            if response.status_code != _CREATED:
                # A redirect, for example. The library takes it for a success.
                error = GitHubUnavailableError("unexpected answer")
        except GitHubException as exc:
            refused = refused_by(exc)
            timed_out = isinstance(exc, RequestTimeout)
            error = GitHubUnavailableError("timeout" if timed_out else "network error")
        if refused is not None:
            await self._limits.remember(who, refused)
            error = _translate(refused, token.installation_id)
        if error is not None:
            # Raised OUTSIDE the except block: the library's exception holds
            # the request with its Authorization header and its body.
            raise error


def _translate(refused: Refused, installation_id: int) -> GitHubAppError:
    unavailable = refused.unavailable()
    if unavailable is not None:
        return unavailable
    if refused.status == 401:
        return GitHubAppAuthenticationError(
            "GitHub rejected the installation token (HTTP 401)."
        )
    # 403: no permission, or the conversation is locked. 404: the pull request or the
    # repository is gone. 422: GitHub refused the content.
    return InstallationAccessDeniedError(installation_id, refused.status)
