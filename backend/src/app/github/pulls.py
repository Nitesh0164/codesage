"""Reading a pull request, as the App: what it is, its files, one file's text.

The credential is an installation token for ONE repository that can only read
(``pull_scope``; for ``get_visibility`` ``visibility_scope``, which reads no code). Any
other token is refused before anything is sent.

The repository is named by GitHub's id, in the path ``/repositories/{id}``: a name
may be old, or belong to somebody else by now.

Commits of a fork are read through the repository the pull request is FOR.
GitHub keeps them there, so no access to the fork is needed, and it still works
when the fork is gone.

**A file is found by walking git's own folder lists**, and then read by the hash of
its content. The address "give me the file at this path" follows symlinks: it
would answer ``docs/readme`` with the content of ``.env``. A folder list says what
each entry is, and its size, before anything is read. It also means that a path
is only ever compared and never becomes part of an address. The price is one
request for each folder on the way.

Everything GitHub sends is checked and bounded, also in size: the names and the
patches are written by whoever opened the pull request. Whatever does not fit
becomes one of our errors. Like everywhere in this package, no error, log or repr
contains a path, content, an address or a token. A request is repeated in one case
only, and once: GitHub asked for a few seconds (``rate_limit``).
"""

import asyncio
import contextlib
import hashlib
import json
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, TypeVar

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
)

from app import __version__
from app.github.client import GITHUB_API_URL, REQUEST_TIMEOUT_SECONDS
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    PermissionEndedError,
)
from app.github.rate_limit import (
    RateLimits,
    Refused,
    installation,
    read_again,
    refused_by,
    stop_at_errors,
)
from app.github.tokens import InstallationToken, TokenScope
from app.review.diff import FileStatus, is_safe_path
from app.review.filters import is_secret_file

PER_PAGE = 100
# Of a larger pull request GitHub lists the first 3000 files and does not say so.
GITHUB_MAX_FILES = 3_000
# One answer in JSON: a page of patches or the list of a large folder.
MAX_JSON_BYTES = 16 * 1024 * 1024
# For one whole answer. The timeout of the library is for each piece of it, so
# an answer that arrives byte by byte would never end.
ANSWER_TIMEOUT_SECONDS = 30.0

_JSON = "application/vnd.github+json"
_RAW = "application/vnd.github.raw+json"
_REGULAR_FILE = frozenset({"100644", "100755", "100664"})
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MAX_NAME_CHARS = 4_096

_CONFIG = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)
_GitHubId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
_Count = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
_Sha = Annotated[str, Field(strict=True, pattern=rf"^(?:{_SHA.pattern})$")]
_Name = Annotated[str, Field(strict=True, min_length=1, max_length=_MAX_NAME_CHARS)]
# JSON can hold half a character ("\\ud800"). It is no text and would fail later,
# wherever somebody writes or sends it: a ValueError here makes it invalid.
_Text = Annotated[
    str, Field(strict=True), AfterValidator(lambda text: text.encode().decode())
]


def pull_scope(github_repository_id: int) -> TokenScope:
    """This repository only, and nothing can be changed with it."""
    return TokenScope.of(
        [github_repository_id], {"contents": "read", "pull_requests": "read"}
    )


def visibility_scope(github_repository_id: int) -> TokenScope:
    """What a repository is, and nothing that is in it."""
    return TokenScope.of([github_repository_id], {"metadata": "read"})


# Asked before EVERY request, not only once per method: a list of files is up to 31
# requests, and a consent can end between two of them. No: ``PermissionEndedError``.
StillAllowed = Callable[[], Awaitable[bool]]


# --- What the caller gets -------------------------------------------------------------


class Visibility(StrEnum):
    PRIVATE = "private"
    # Of a company: everybody in it may read it, whoever that is.
    INTERNAL = "internal"
    PUBLIC = "public"


@dataclass(frozen=True)
class RepositoryState:
    visibility: Visibility
    # GitHub's own time of the repository.
    updated_at: datetime


@dataclass(frozen=True)
class PullState:
    head_sha: str
    base_sha: str
    state: Literal["open", "closed"]
    draft: bool
    changed_files: int
    additions: int
    deletions: int
    # Another repository than the one asked about: a fork. None: it is deleted.
    head_repository_id: int | None


@dataclass(frozen=True)
class PullFileEntry:
    """One changed file. Names and patch are not shown when it is printed."""

    path: str = field(repr=False)
    previous_path: str | None = field(repr=False)
    status: FileStatus
    additions: int
    deletions: int
    # None: GitHub shows none (binary, too large, or only renamed), or the old or
    # the new name is that of a file with secrets.
    patch: str | None = field(repr=False)
    # Of the content. None if GitHub gives none.
    blob_sha: str | None


@dataclass(frozen=True)
class TooManyFiles:
    actual: int
    allowed: int


@dataclass(frozen=True)
class PullChanged:
    """Something was pushed while the list was read. It may be a mixture."""


@dataclass(frozen=True)
class Missing:
    """That commit has nothing at this path."""


@dataclass(frozen=True)
class NotText:
    """A folder, a symlink, a submodule, or not UTF-8. A symlink is not followed."""


@dataclass(frozen=True)
class TooLarge:
    """More bytes than asked for. Nothing of it is returned."""


# --- What GitHub sends ----------------------------------------------------------------


class _Repository(BaseModel):
    model_config = _CONFIG

    id: _GitHubId


class _WholeRepository(BaseModel):
    model_config = _CONFIG

    id: _GitHubId
    # Both have to be there, and to say the same.
    private: StrictBool
    visibility: Visibility
    updated_at: AwareDatetime


class _Base(BaseModel):
    model_config = _CONFIG

    sha: _Sha
    repo: _Repository


class _Head(BaseModel):
    model_config = _CONFIG

    sha: _Sha
    # No default: null is an answer, a missing field is not.
    repo: _Repository | None


class _Pull(BaseModel):
    model_config = _CONFIG

    number: _GitHubId
    state: Literal["open", "closed"]
    draft: StrictBool = False
    changed_files: _Count
    additions: _Count
    deletions: _Count
    head: _Head
    base: _Base


class _File(BaseModel):
    model_config = _CONFIG

    filename: _Name
    previous_filename: _Name | None = None
    status: FileStatus
    additions: _Count
    deletions: _Count
    patch: _Text | None = None
    sha: _Sha | None = None


class _FilePage(BaseModel):
    model_config = _CONFIG

    files: Annotated[tuple[_File, ...], Field(max_length=PER_PAGE)]


class _TreeEntry(BaseModel):
    model_config = _CONFIG

    path: _Text
    mode: _Text
    type: _Text
    sha: _Sha
    # Only files have one.
    size: Annotated[int, Field(strict=True, ge=0)] | None = None


class _Tree(BaseModel):
    model_config = _CONFIG

    tree: tuple[_TreeEntry, ...]
    truncated: StrictBool


_Model = TypeVar("_Model", bound=BaseModel)


# --- The client -----------------------------------------------------------------------


class GitHubPulls:
    def __init__(
        self,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        answer_timeout_seconds: float = ANSWER_TIMEOUT_SECONDS,
        *,
        limits: RateLimits | None = None,
    ) -> None:
        self._limits = limits or RateLimits()
        self._timeout = timeout_seconds
        self._answer_timeout = answer_timeout_seconds

    async def get_visibility(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        still_allowed: StillAllowed,
    ) -> RepositoryState:
        """Who may read this repository, at this moment. What is not perfectly clear
        is an error, so that nobody takes it for "private"."""
        if token.scope != visibility_scope(github_repository_id):
            raise ValueError("the token is not limited to this question")
        async with self._reader(token, still_allowed) as github:
            answer = await github.json(f"/repositories/{github_repository_id}")
        found = _checked(_WholeRepository, answer)
        is_public = found.visibility is Visibility.PUBLIC
        if found.id != github_repository_id or found.private is is_public:
            raise GitHubUnavailableError("unexpected answer")
        return RepositoryState(found.visibility, found.updated_at)

    async def get_pull(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        still_allowed: StillAllowed,
    ) -> PullState:
        _require_scope(token, github_repository_id)
        _require_number(number)
        async with self._reader(token, still_allowed) as github:
            return await github.pull(github_repository_id, number)

    async def list_files(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        pull: PullState,
        max_files: int,
        still_allowed: StillAllowed,
    ) -> list[PullFileEntry] | TooManyFiles | PullChanged:
        """All files of ``pull`` (from ``get_pull``), or none of them.

        GitHub lists the files of whatever is the newest commit when a page is
        asked for. So the pull request is asked for again afterwards, and the
        list only counts if it is still at the same commits.
        """
        _require_scope(token, github_repository_id)
        _require_number(number)
        if type(max_files) is not int or not 0 < max_files <= GITHUB_MAX_FILES:
            raise ValueError("max_files is out of range")
        if pull.changed_files > max_files:
            return TooManyFiles(pull.changed_files, max_files)

        found: dict[str, PullFileEntry] = {}
        pages = -(-pull.changed_files // PER_PAGE)
        async with self._reader(token, still_allowed) as github:
            for page in range(1, pages + 1):
                answer = await github.json(
                    f"/repositories/{github_repository_id}/pulls/{number}/files"
                    f"?per_page={PER_PAGE}&page={page}"
                )
                for item in _checked(_FilePage, {"files": answer}).files:
                    found[item.filename] = _entry(item)
            after = await github.pull(github_repository_id, number)

        if (after.head_sha, after.base_sha, after.changed_files) != (
            pull.head_sha,
            pull.base_sha,
            pull.changed_files,
        ):
            return PullChanged()
        if len(found) != pull.changed_files:
            # Never half a list as if it were the whole one.
            raise GitHubUnavailableError("incomplete listing")
        return list(found.values())

    async def get_file(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        path: str,
        ref: str,
        max_bytes: int,
        still_allowed: StillAllowed,
    ) -> str | NotText | TooLarge | Missing:
        """The text of one file at the commit ``ref`` (the ``head_sha``).

        ``Missing`` is only said after a complete list of the folder. If the
        commit or the repository cannot be read, that is an error.
        """
        _require_scope(token, github_repository_id)
        if not isinstance(ref, str) or not _SHA.fullmatch(ref):
            # A branch would be another commit a moment later.
            raise ValueError("ref has to be the hash of a commit")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes has to be a number above zero")
        # The caller filters already. Here it is for whoever forgets to.
        if not is_safe_path(path):
            raise ValueError("not a path inside a repository")
        if is_secret_file(path):
            raise ValueError("a file that may hold secrets is never read")

        async with self._reader(token, still_allowed) as github:
            return await _file_text(
                github, github_repository_id, path, ref=ref, max_bytes=max_bytes
            )

    @contextlib.asynccontextmanager
    async def _reader(
        self, token: InstallationToken, still_allowed: StillAllowed
    ) -> AsyncIterator["_Reader"]:
        # One client for one operation. An answer that is read piece by piece
        # needs it open until the end, and making one is slow (it loads all
        # certificates), so there is not one for each request.
        async with GitHub(
            base_url=GITHUB_API_URL,
            timeout=self._timeout,
            user_agent=f"codesage/{__version__}",
            # Code of a repository is written to no disk.
            http_cache=False,
            auto_retry=False,
            # The token goes to GitHub's API and nowhere a redirect points.
            follow_redirects=False,
            async_event_hooks={"response": [stop_at_errors, _only_plain_answers]},
        ) as github:
            yield _Reader(
                github, token, self._answer_timeout, still_allowed, self._limits
            )


class _Reader:
    """The requests of one operation, with its token and one open client."""

    def __init__(
        self,
        github: GitHub[Any],
        token: InstallationToken,
        answer_timeout: float,
        still_allowed: StillAllowed,
        limits: RateLimits,
    ) -> None:
        self._limits = limits
        self._github = github
        self._token = token
        self._answer_timeout = answer_timeout
        self._still_allowed = still_allowed

    async def pull(self, repository_id: int, number: int) -> PullState:
        pull = _checked(
            _Pull, await self.json(f"/repositories/{repository_id}/pulls/{number}")
        )
        if pull.number != number or pull.base.repo.id != repository_id:
            raise GitHubUnavailableError("unexpected answer")
        return PullState(
            head_sha=pull.head.sha,
            base_sha=pull.base.sha,
            state=pull.state,
            draft=pull.draft,
            changed_files=pull.changed_files,
            additions=pull.additions,
            deletions=pull.deletions,
            head_repository_id=None if pull.head.repo is None else pull.head.repo.id,
        )

    async def find(self, repository_id: int, tree: str, name: str) -> _TreeEntry | None:
        """The entry of this name in one folder, without what is below it."""
        listed = _checked(
            _Tree,
            await self.json(f"/repositories/{repository_id}/git/trees/{tree}"),
        )
        found = [entry for entry in listed.tree if entry.path == name]
        if len(found) > 1 or (not found and listed.truncated):
            raise GitHubUnavailableError("incomplete listing")
        return found[0] if found else None

    async def json(self, path: str) -> Any:
        content = await self.read(path, accept=_JSON, max_bytes=MAX_JSON_BYTES)
        if content is None:
            # Asking again would not make it smaller.
            raise GitHubAppError("An answer of GitHub is too large.")
        readable, answer = True, None
        try:
            answer = json.loads(content)
        except (ValueError, RecursionError):
            readable = False
        if not readable:
            raise GitHubUnavailableError("unreadable answer")
        return answer

    async def read(self, path: str, *, accept: str, max_bytes: int) -> bytes | None:
        """One GET, and one more if GitHub wants a few seconds. ``None``: the answer
        has more than ``max_bytes``."""
        return await read_again(
            lambda: self._read(path, accept=accept, max_bytes=max_bytes)
        )

    async def _read(self, path: str, *, accept: str, max_bytes: int) -> bytes | None:
        who = installation(self._token.installation_id)
        await self._limits.ask_first(who, may_wait=True)
        # After the waiting: this is the answer for the moment of the request.
        if not await self._still_allowed():
            raise PermissionEndedError
        error: GitHubAppError | None = None
        refused: Refused | None = None
        content: bytes | None = None
        secret = self._token.token.get_secret_value()
        try:
            async with asyncio.timeout(self._answer_timeout):
                response: Any = await self._github.arequest(
                    "GET",
                    path,
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Accept": accept,
                        # Packed, a few bytes could become gigabytes in one
                        # step, before they can be counted.
                        "Accept-Encoding": "identity",
                    },
                    stream=True,
                )
                try:
                    content = await _at_most(response.raw_response, max_bytes)
                finally:
                    await response.raw_response.aclose()
        except TimeoutError:
            error = GitHubUnavailableError("timeout")
        except GitHubException as exc:
            refused = refused_by(exc)
            timed_out = isinstance(exc, RequestTimeout)
            error = GitHubUnavailableError("timeout" if timed_out else "network error")
        except Exception:
            # While reading, errors come from the layer below the library, which
            # is not imported in this project.
            error = GitHubUnavailableError("network error")
        if refused is not None:
            await self._limits.remember(who, refused)
            error = _translate(refused, self._token.installation_id)
        if error is not None:
            # Raised OUTSIDE the except block: the library's exception holds
            # the request with its Authorization header.
            raise error
        return content


async def _file_text(
    github: _Reader, repository_id: int, path: str, *, ref: str, max_bytes: int
) -> str | NotText | TooLarge | Missing:
    *folders, name = path.split("/")
    tree = ref
    for folder in folders:
        step = await github.find(repository_id, tree, folder)
        if step is None or step.type != "tree":
            # Also if it is a symlink to a folder: git has nothing below it.
            return Missing()
        tree = step.sha
    file = await github.find(repository_id, tree, name)
    if file is None:
        return Missing()
    if file.type != "blob" or file.mode not in _REGULAR_FILE:
        return NotText()
    if file.size is None:
        raise GitHubUnavailableError("unexpected answer")
    if file.size > max_bytes:
        return TooLarge()

    content = await github.read(
        f"/repositories/{repository_id}/git/blobs/{file.sha}",
        accept=_RAW,
        max_bytes=max_bytes,
    )
    if content is None:
        return TooLarge()
    if _blob_sha(content, like=file.sha) != file.sha:
        # An error page, or cut off. Not what the commit contains.
        raise GitHubUnavailableError("unexpected answer")
    if b"\0" in content:
        return NotText()
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return NotText()


async def _at_most(response: Any, max_bytes: int) -> bytes | None:
    announced = response.headers.get("content-length", "")
    if (
        announced.isascii()
        and announced.isdigit()
        and len(announced) < 20
        and int(announced) > max_bytes
    ):
        return None
    # Counted anyway: the header may be missing or wrong.
    content = bytearray()
    async for piece in response.aiter_bytes():
        content += piece
        if len(content) > max_bytes:
            return None
    return bytes(content)


def _entry(item: _File) -> PullFileEntry:
    if (
        item.status in (FileStatus.RENAMED, FileStatus.COPIED)
        and item.previous_filename is None
    ):
        # The old name decides too whether a patch may be read.
        raise GitHubUnavailableError("unexpected answer")
    for name in (item.filename, item.previous_filename or ""):
        if any(unicodedata.category(char) == "Cc" for char in name):
            # git allows it. Nothing good is called like that, and asking
            # GitHub again would change nothing.
            raise GitHubAppError("A file name of the pull request is not usable.")
    secret = is_secret_file(item.filename) or (
        item.previous_filename is not None and is_secret_file(item.previous_filename)
    )
    return PullFileEntry(
        path=item.filename,
        previous_path=item.previous_filename,
        status=item.status,
        additions=item.additions,
        deletions=item.deletions,
        # GitHub sent it. Here it ends, so no caller can use it by mistake.
        patch=None if secret else item.patch,
        blob_sha=item.sha,
    )


def _blob_sha(content: bytes, *, like: str) -> str:
    """git's hash of a file. Not for security: it is how git names content."""
    data = b"blob %d\0" % len(content) + content
    if len(like) == 64:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _require_scope(token: InstallationToken, github_repository_id: int) -> None:
    if token.scope != pull_scope(github_repository_id):
        raise ValueError("the token is not limited to reading this repository")


def _require_number(number: int) -> None:
    if type(number) is not int or number <= 0:
        raise ValueError("not a pull request number")


def _checked(model: type[_Model], answer: Any) -> _Model:
    checked: _Model | None = None
    with contextlib.suppress(ValidationError):
        checked = model.model_validate(answer)
    if checked is None:
        # Outside the block above: the validation error holds the answer.
        raise GitHubUnavailableError("unexpected answer")
    return checked


async def _only_plain_answers(response: Any) -> None:
    """A hook, see ``stop_at_errors``. A redirect, for example: the library takes it
    for a success. Packed was not asked for, and its real size cannot be known."""
    packed = response.headers.get("content-encoding", "identity") != "identity"
    if response.status_code != 200 or packed:
        raise Refused(response.status_code, None)


def _translate(refused: Refused, installation_id: int) -> GitHubAppError:
    unavailable = refused.unavailable()
    if unavailable is not None:
        return unavailable
    status = refused.status
    if status < 400:
        return GitHubUnavailableError("unexpected answer")
    if status == 401:
        return GitHubAppAuthenticationError(
            "GitHub rejected the installation token (HTTP 401)."
        )
    if status == 409:
        # GitHub cannot read the repository right now.
        return GitHubUnavailableError(f"HTTP {status}")
    # 403: no permission. 404: the repository, the pull request or the commit is
    # gone, or this token may not see it.
    return InstallationAccessDeniedError(installation_id, status)
