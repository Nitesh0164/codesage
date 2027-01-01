"""What a signed-in user may see, asked from GitHub with the user's token.

Two requests, both part of GitHub's REST API for GitHub Apps:

    GET /user/installations
        the installations of OUR App that this user can reach
    GET /user/installations/{id}/repositories
        the repositories of one installation that this user can reach,
        each with a ``permissions`` object (admin, maintain, push, triage,
        pull)

"Can reach" is decided by GitHub from the user's real permissions at that
moment. CodeSage never works this out itself.

The second listing also answers one question about ONE repository: "does
this user administer it, right now?" (``find_installation_repository``,
asked before consent is given or withdrawn). The pages are read until the
repository shows up; "it is not there" is only said after a complete
listing.

Both answers come in pages of at most 100. A listing is only returned when
it is COMPLETE: a failed page, a page count beyond the request budget or
fewer items than GitHub announced raises an error instead. The caller then
keeps what it had; half a list never replaces a whole one.

Like the other clients in this package: every failure becomes one of our
own errors, raised outside the ``except`` block, so no library exception
(which holds the request and its Authorization header) travels further.
There are no automatic retries and no cache.
"""

import time
from collections.abc import Callable
from typing import Annotated, Any, Protocol, TypeVar

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    ValidationError,
)

from app import __version__
from app.github.client import GITHUB_API_URL, REQUEST_TIMEOUT_SECONDS
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.github.rate_limit import (
    RateLimits,
    Refused,
    refused_by,
    stop_at_errors,
    user,
)
from app.github.webhook_payloads import InstallationData, RepositoryData

PER_PAGE = 100

_CONFIG = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)
_GitHubId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
_Count = Annotated[int, Field(strict=True, ge=0)]

# GitHub's permission flags, strongest first, and the role each one stands
# for. "push" is GitHub's old name for write, "pull" for read.
_FLAG_TO_PERMISSION: tuple[tuple[str, str], ...] = (
    ("admin", "admin"),
    ("maintain", "maintain"),
    ("push", "write"),
    ("triage", "triage"),
    ("pull", "read"),
)


class RepositoryPermissions(BaseModel):
    """A missing flag counts as False: no flag, no permission."""

    model_config = _CONFIG

    admin: StrictBool = False
    maintain: StrictBool = False
    push: StrictBool = False
    triage: StrictBool = False
    pull: StrictBool = False

    def highest(self) -> str | None:
        """The strongest role that is set, or ``None`` if none is."""
        for flag, permission in _FLAG_TO_PERMISSION:
            if getattr(self, flag):
                return permission
        return None


class UserInstallation(BaseModel):
    model_config = _CONFIG

    id: _GitHubId
    suspended_at: AwareDatetime | None = None


class UserRepository(BaseModel):
    """Id and permissions only. No name, no description, no URL."""

    model_config = _CONFIG

    id: _GitHubId
    # Missing or null = GitHub did not say = no permission.
    permissions: RepositoryPermissions | None = None

    def permission(self) -> str | None:
        return None if self.permissions is None else self.permissions.highest()


class _InstallationsPage(BaseModel):
    model_config = _CONFIG

    total_count: _Count
    installations: tuple[UserInstallation, ...]

    def split(self) -> tuple[int, tuple[UserInstallation, ...]]:
        return self.total_count, self.installations


class _RepositoriesPage(BaseModel):
    model_config = _CONFIG

    total_count: _Count
    repositories: tuple[UserRepository, ...]

    def split(self) -> tuple[int, tuple[UserRepository, ...]]:
        return self.total_count, self.repositories


class _DetailedInstallationsPage(BaseModel):
    model_config = _CONFIG

    total_count: _Count
    installations: tuple[InstallationData, ...]

    def split(self) -> tuple[int, tuple[InstallationData, ...]]:
        return self.total_count, self.installations


class _DetailedRepositoriesPage(BaseModel):
    model_config = _CONFIG

    total_count: _Count
    repositories: tuple[RepositoryData, ...]

    def split(self) -> tuple[int, tuple[RepositoryData, ...]]:
        return self.total_count, self.repositories


class _HasId(Protocol):
    @property
    def id(self) -> int: ...


_Item = TypeVar("_Item", bound=_HasId)
_Page = TypeVar("_Page", bound=BaseModel)


class RequestBudget:
    """How much one sync may ask GitHub: a number of requests and a time.

    One sync of one user shares one budget across all its listings. That
    bounds what a single account with very many repositories can cost, in
    requests against GitHub's rate limit and in worker time.
    """

    def __init__(
        self,
        max_requests: int,
        max_seconds: float,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        self._left = max_requests
        self._timer = timer
        self._deadline = timer() + max_seconds
        self.used = 0

    def spend(self) -> None:
        """Account for one request, or refuse it."""
        if self._left <= 0 or self._timer() >= self._deadline:
            raise ListingTooLargeError
        self._left -= 1
        self.used += 1


class GitHubUserClient:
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
            # A rate limit is reported to the caller, who waits. The
            # library would otherwise sleep inside the job, for minutes.
            auto_retry=False,
            # The request carries the user's token. It goes to GitHub's
            # API and nowhere a redirect might point.
            follow_redirects=False,
            async_event_hooks={"response": [stop_at_errors]},
        )

    async def _get(self, path: str, access_token: SecretStr) -> Any:
        who = user(access_token)
        await self._limits.ask_first(who)
        error: GitHubAppError | None = None
        refused: Refused | None = None
        payload: Any = None
        try:
            response = await self._github.arequest(
                "GET",
                path,
                headers={"Authorization": f"Bearer {access_token.get_secret_value()}"},
            )
            if response.status_code == 200:
                payload = response.json()
            else:
                error = GitHubUnavailableError(f"HTTP {response.status_code}")
        except GitHubException as exc:
            refused = refused_by(exc)
            timed_out = isinstance(exc, RequestTimeout)
            # Connection refused, DNS failure, TLS error, ...
            error = GitHubUnavailableError("timeout" if timed_out else "network error")
        except ValueError:
            error = GitHubUnavailableError("unreadable answer")
        if refused is not None:
            await self._limits.remember(who, refused)
            error = _translate(refused)
        if error is not None:
            # Outside the except block: no link to the library exception.
            raise error
        return payload

    async def list_installations(
        self, access_token: SecretStr, budget: RequestBudget
    ) -> list[UserInstallation]:
        """Every installation of the App that this user can reach."""
        return await self._list(
            "/user/installations",
            access_token,
            budget,
            lambda payload: _page(_InstallationsPage, payload).split(),
        )

    async def list_installation_repositories(
        self, access_token: SecretStr, installation_id: int, budget: RequestBudget
    ) -> list[UserRepository]:
        """Every repository of one installation that this user can reach.

        Raises ``UserRequestRefusedError`` if GitHub answers 403 or 404:
        the user cannot reach this installation (any more).
        """
        return await self._list(
            f"/user/installations/{installation_id}/repositories",
            access_token,
            budget,
            lambda payload: _page(_RepositoriesPage, payload).split(),
        )

    async def find_installation_repository(
        self,
        access_token: SecretStr,
        installation_id: int,
        repository_id: int,
        budget: RequestBudget,
    ) -> UserRepository | None:
        """One repository of one installation, as this user can reach it
        right now. ``None``: a COMPLETE listing does not contain it.

        Stops at the page that holds the repository, so the usual cost is
        one request. "Not there" needs every page: an incomplete listing
        raises (``GitHubUnavailableError``), it is never taken for a no.

        Raises ``UserRequestRefusedError`` if GitHub answers 403 or 404:
        the user cannot reach this installation (any more).
        """
        found = await self._list(
            f"/user/installations/{installation_id}/repositories",
            access_token,
            budget,
            lambda payload: _page(_RepositoriesPage, payload).split(),
            wanted=repository_id,
        )
        for repository in found:
            if repository.id == repository_id:
                return repository
        return None

    async def describe_installations(
        self, access_token: SecretStr, budget: RequestBudget
    ) -> list[InstallationData]:
        """The same listing with the account and its settings.

        Only for the development command that records a real installation
        (``app.cli.access_check``). The access sync never asks for names.
        """
        return await self._list(
            "/user/installations",
            access_token,
            budget,
            lambda payload: _page(_DetailedInstallationsPage, payload).split(),
        )

    async def describe_installation_repositories(
        self, access_token: SecretStr, installation_id: int, budget: RequestBudget
    ) -> list[RepositoryData]:
        """The same listing with names. Development command only."""
        return await self._list(
            f"/user/installations/{installation_id}/repositories",
            access_token,
            budget,
            lambda payload: _page(_DetailedRepositoriesPage, payload).split(),
        )

    async def _list(
        self,
        path: str,
        access_token: SecretStr,
        budget: RequestBudget,
        parse: Callable[[Any], tuple[int, tuple[_Item, ...]]],
        wanted: int | None = None,
    ) -> list[_Item]:
        """Every item, or, with ``wanted``, just that one as soon as a page
        holds it (the rest of the listing is then not asked for)."""
        # Keyed by id: an item that shows up on two pages (the list moved
        # while we were reading it) is counted once.
        found: dict[int, _Item] = {}
        received = 0
        page = 1
        while True:
            budget.spend()
            payload = await self._get(
                f"{path}?per_page={PER_PAGE}&page={page}", access_token
            )
            announced, items = parse(payload)
            for item in items:
                found[item.id] = item
            if wanted is not None and wanted in found:
                return [found[wanted]]
            received += len(items)
            if len(items) < PER_PAGE or received >= announced:
                break
            page += 1
        if len(found) < announced:
            # GitHub announced more than it delivered. Not a complete list.
            raise GitHubUnavailableError("incomplete listing")
        return list(found.values())


def _page(model: type[_Page], payload: Any) -> _Page:
    """Check one page of a listing against its model."""
    try:
        page = model.model_validate(payload)
    except ValidationError:
        page = None
    if page is None:
        # Outside the except block: the validation error holds the answer.
        raise GitHubUnavailableError("unexpected answer")
    return page


def _translate(refused: Refused) -> GitHubAppError:
    """Map an answer that is an error to one of ours. First the limits: they can
    arrive as a 403 as well, and must not be taken for a no."""
    unavailable = refused.unavailable()
    if unavailable is not None:
        return unavailable
    status = refused.status
    if status == 401:
        return UserTokenRejectedError()
    if status in (403, 404):
        return UserRequestRefusedError(status)
    return GitHubUnavailableError(f"HTTP {status}")
