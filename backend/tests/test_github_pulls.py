"""Reading a pull request as the App (``app.github.pulls``). GitHub is mocked."""

import asyncio
import gzip
import hashlib
import json
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.github import pulls
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    PermissionEndedError,
)
from app.github.pulls import (
    GitHubPulls,
    Missing,
    NotText,
    PullChanged,
    PullFileEntry,
    PullState,
    TooLarge,
    TooManyFiles,
    Visibility,
    pull_scope,
    visibility_scope,
)
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope
from support.github import API, DUMMY_TOKEN, NOW

REPOSITORY, FORK, NUMBER = 701, 909, 12
ROOT = f"{API}/repositories/{REPOSITORY}"
PULL = f"{ROOT}/pulls/{NUMBER}"
FILES = f"{PULL}/files"
HEAD, BASE, OTHER = "a" * 40, "b" * 40, "c" * 40
MARK = "leak-marker"


def _token(scope: TokenScope | None = None) -> InstallationToken:
    return InstallationToken(
        installation_id=42,
        scope=scope or pull_scope(REPOSITORY),
        token=SecretStr(DUMMY_TOKEN),
        expires_at=NOW + timedelta(hours=1),
    )


def _pull(**changes: Any) -> dict[str, Any]:
    return {
        "number": NUMBER,
        "state": "open",
        "draft": False,
        "changed_files": 2,
        "additions": 5,
        "deletions": 1,
        "title": MARK,
        "head": {"sha": HEAD, "repo": {"id": REPOSITORY}},
        "base": {"sha": BASE, "repo": {"id": REPOSITORY}},
        **changes,
    }


def _state(**changes: Any) -> PullState:
    values = {
        "head_sha": HEAD,
        "base_sha": BASE,
        "state": "open",
        "draft": False,
        "changed_files": 2,
        "additions": 5,
        "deletions": 1,
        "head_repository_id": REPOSITORY,
        **changes,
    }
    return PullState(**values)


def _file(name: str = "src/a.py", **changes: Any) -> dict[str, Any]:
    return {
        "sha": OTHER,
        "filename": name,
        "status": "modified",
        "additions": 2,
        "deletions": 1,
        "patch": f"@@ -1 +1 @@\n-{MARK}\n+x",
        **changes,
    }


async def _yes() -> bool:
    return True


async def _get_pull() -> PullState:
    return await GitHubPulls().get_pull(
        _token(), github_repository_id=REPOSITORY, number=NUMBER, still_allowed=_yes
    )


async def _list(
    pull: PullState | None = None, max_files: int = 300
) -> list[PullFileEntry] | TooManyFiles | PullChanged:
    return await GitHubPulls().list_files(
        _token(),
        github_repository_id=REPOSITORY,
        number=NUMBER,
        pull=pull or _state(),
        max_files=max_files,
        still_allowed=_yes,
    )


async def _get_file(
    path: str = "src/app/a.py", *, max_bytes: int = 1000, **changes: Any
) -> str | NotText | TooLarge | Missing:
    values = {
        "github_repository_id": REPOSITORY,
        "ref": HEAD,
        "still_allowed": _yes,
        **changes,
    }
    return await GitHubPulls().get_file(
        _token(), path=path, max_bytes=max_bytes, **values
    )


def _blob(content: bytes) -> str:
    data = b"blob %d\0" % len(content) + content
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _entry(name: str, mode: str, kind: str, sha: str, **more: Any) -> dict[str, Any]:
    return {"path": name, "mode": mode, "type": kind, "sha": sha, **more}


def _tree(
    router: respx.MockRouter,
    sha: str,
    *entries: dict[str, Any],
    truncated: bool = False,
) -> respx.Route:
    return router.get(f"{ROOT}/git/trees/{sha}").respond(
        200, json={"sha": sha, "tree": list(entries), "truncated": truncated}
    )


def _src_app(router: respx.MockRouter, *entries: dict[str, Any]) -> None:
    """The folder ``src/app`` of the commit."""
    _tree(
        router,
        HEAD,
        _entry("README.md", "100644", "blob", OTHER, size=1),
        _entry("src", "040000", "tree", "1" * 40),
    )
    _tree(router, "1" * 40, _entry("app", "040000", "tree", "2" * 40))
    _tree(router, "2" * 40, *entries)


def _with_file(
    router: respx.MockRouter, content: bytes, *, size: int | None = None
) -> respx.Route:
    sha = _blob(content)
    _src_app(
        router,
        _entry(
            "a.py", "100644", "blob", sha, size=len(content) if size is None else size
        ),
    )
    return router.get(f"{ROOT}/git/blobs/{sha}").respond(200, content=content)


# --- The credential -------------------------------------------------------------------


def test_the_scope_is_one_repository_and_can_only_read() -> None:
    assert pull_scope(REPOSITORY).request_body() == {
        "repository_ids": [REPOSITORY],
        "permissions": {"contents": "read", "pull_requests": "read"},
    }


@pytest.mark.parametrize(
    "scope",
    [
        UNRESTRICTED,
        pull_scope(REPOSITORY + 1),
        TokenScope.of([REPOSITORY]),
        TokenScope.of([REPOSITORY], {"contents": "read"}),
        TokenScope.of([REPOSITORY], {"contents": "read", "pull_requests": "write"}),
        TokenScope.of(None, {"contents": "read", "pull_requests": "read"}),
    ],
)
async def test_a_token_for_anything_else_is_not_sent(
    http_mock: respx.MockRouter, scope: TokenScope
) -> None:
    client, token = GitHubPulls(), _token(scope)
    where: Any = {"github_repository_id": REPOSITORY, "still_allowed": _yes}
    for call in (
        client.get_pull(token, number=NUMBER, **where),
        client.list_files(token, number=NUMBER, pull=_state(), max_files=5, **where),
        client.get_file(token, path="a.py", ref=HEAD, max_bytes=5, **where),
    ):
        with pytest.raises(ValueError, match="not limited to reading"):
            await call
    assert not http_mock.calls


@pytest.mark.parametrize("number", [0, -1, True, "12", "12/../../x"])
async def test_only_a_number_gets_into_the_address(
    http_mock: respx.MockRouter, number: Any
) -> None:
    where = {
        "github_repository_id": REPOSITORY,
        "number": number,
        "still_allowed": _yes,
    }
    with pytest.raises(ValueError, match="pull request number"):
        await GitHubPulls().get_pull(_token(), **where)
    with pytest.raises(ValueError, match="pull request number"):
        await GitHubPulls().list_files(_token(), pull=_state(), max_files=5, **where)
    assert not http_mock.calls


# --- Is it private? -------------------------------------------------------------------


def _whole(**changes: Any) -> dict[str, Any]:
    values = {
        "id": REPOSITORY,
        "private": True,
        "visibility": "private",
        "updated_at": "2026-12-01T12:00:00Z",
        "full_name": MARK,
    }
    return {k: v for k, v in (values | changes).items() if v is not ...}


async def _seen(scope: TokenScope | None = None) -> Visibility:
    found = await GitHubPulls().get_visibility(
        _token(scope or visibility_scope(REPOSITORY)),
        github_repository_id=REPOSITORY,
        still_allowed=_yes,
    )
    assert found.updated_at.isoformat() == "2026-12-01T12:00:00+00:00"
    return found.visibility


def test_the_scope_of_that_question_reads_no_code() -> None:
    assert visibility_scope(REPOSITORY).request_body() == {
        "repository_ids": [REPOSITORY],
        "permissions": {"metadata": "read"},
    }


@pytest.mark.parametrize(
    "scope",
    [UNRESTRICTED, pull_scope(REPOSITORY), visibility_scope(REPOSITORY + 1)],
)
async def test_no_other_token_asks_it(
    http_mock: respx.MockRouter, scope: TokenScope
) -> None:
    with pytest.raises(ValueError, match="not limited to this question"):
        await _seen(scope)
    assert not http_mock.calls


@pytest.mark.parametrize(
    ("private", "word"), [(True, "private"), (True, "internal"), (False, "public")]
)
async def test_who_may_read_a_repository(
    http_mock: respx.MockRouter, private: bool, word: str
) -> None:
    http_mock.get(ROOT).respond(200, json=_whole(private=private, visibility=word))
    assert await _seen() == word


@pytest.mark.parametrize(
    "answer",
    [
        _whole(id=FORK),
        _whole(private=False),
        _whole(visibility="public"),
        _whole(private=False, visibility="internal"),
        _whole(private=...),
        _whole(private=None),
        _whole(private="true"),
        _whole(private=1),
        _whole(visibility=...),
        _whole(visibility="secret"),
        _whole(updated_at=...),
        _whole(updated_at="2026-12-01T12:00:00"),
        [],
        None,
    ],
)
async def test_what_is_not_clear_is_an_error(
    http_mock: respx.MockRouter, answer: Any
) -> None:
    http_mock.get(ROOT).respond(200, json=answer)
    with pytest.raises(GitHubUnavailableError) as caught:
        await _seen()
    assert MARK not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("status", [301, 401, 403, 404, 451, 500])
async def test_no_answer_is_an_error(http_mock: respx.MockRouter, status: int) -> None:
    http_mock.get(ROOT).respond(status, json=_whole())
    with pytest.raises(GitHubAppError):
        await _seen()


# --- The pull request -----------------------------------------------------------------


async def test_a_pull_request_is_its_numbers_and_hashes(
    http_mock: respx.MockRouter,
) -> None:
    route = http_mock.get(PULL).respond(200, json=_pull())

    assert await _get_pull() == _state()

    (call,) = route.calls
    sent = call.request.headers
    assert sent["authorization"] == f"Bearer {DUMMY_TOKEN}"
    assert sent["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    ("repo", "expected"), [({"id": FORK}, FORK), (None, None)], ids=["fork", "deleted"]
)
async def test_the_head_may_be_in_a_fork_or_in_no_repository_any_more(
    http_mock: respx.MockRouter, repo: Any, expected: int | None
) -> None:
    http_mock.get(PULL).respond(200, json=_pull(head={"sha": HEAD, "repo": repo}))

    assert (await _get_pull()).head_repository_id == expected


async def test_closed_drafts_are_told_apart(http_mock: respx.MockRouter) -> None:
    http_mock.get(PULL).respond(200, json=_pull(state="closed", draft=True))

    assert await _get_pull() == _state(state="closed", draft=True)


_REPO = {"id": REPOSITORY}


@pytest.mark.parametrize(
    "answer",
    [
        [],
        None,
        "text",
        _pull(number=13),
        _pull(number="12"),
        _pull(state="merged"),
        _pull(draft="no"),
        _pull(changed_files=-1),
        _pull(changed_files=2**31),
        _pull(changed_files=10**400),
        _pull(changed_files=2.0),
        _pull(changed_files=True),
        _pull(additions="5"),
        _pull(deletions=None),
        _pull(head=None),
        _pull(head={"sha": HEAD}),
        _pull(head={"sha": HEAD, "repo": {"id": 0}}),
        _pull(head={"sha": HEAD, "repo": {"id": 2**63}}),
        _pull(head={"sha": "main", "repo": _REPO}),
        _pull(head={"sha": HEAD + "\n", "repo": _REPO}),
        _pull(head={"sha": "../" + "a" * 37, "repo": _REPO}),
        _pull(head={"sha": HEAD.upper(), "repo": _REPO}),
        _pull(base={"sha": BASE, "repo": None}),
        # Somebody else's pull request.
        _pull(base={"sha": BASE, "repo": {"id": FORK}}),
    ],
    ids=lambda answer: str(answer)[-60:],
)
async def test_an_answer_of_another_shape_is_an_error_of_ours(
    http_mock: respx.MockRouter, answer: Any
) -> None:
    http_mock.get(PULL).respond(200, content=json.dumps(answer).encode())

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await _get_pull()

    _tells_nothing(caught.value)


@pytest.mark.parametrize("body", [b"", b"<html>", b"\xff", b"[" * 200_000])
async def test_an_answer_that_is_no_json_is_an_error_of_ours(
    http_mock: respx.MockRouter, body: bytes
) -> None:
    http_mock.get(PULL).respond(200, content=body)

    with pytest.raises(GitHubUnavailableError, match="unreadable answer") as caught:
        await _get_pull()

    _tells_nothing(caught.value)


async def test_an_answer_without_end_is_not_read_to_its_end(
    http_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pulls, "MAX_JSON_BYTES", 1000)
    body = Body(b"x" * 400, times=1000)
    http_mock.get(PULL).mock(return_value=httpx.Response(200, stream=body))

    with pytest.raises(GitHubAppError, match="too large") as caught:
        await _get_pull()

    assert not isinstance(caught.value, GitHubUnavailableError)
    assert body.sent == 3


# --- Its files ------------------------------------------------------------------------


async def test_the_files_come_with_their_patches(http_mock: respx.MockRouter) -> None:
    http_mock.get(FILES, params={"per_page": 100, "page": 1}).respond(
        200,
        json=[
            _file("src/a.py"),
            _file("b.png", status="renamed", previous_filename="c.png", patch=None),
        ],
    )
    http_mock.get(PULL).respond(200, json=_pull())

    found = await _list()

    assert isinstance(found, list)
    assert [(f.path, f.previous_path, f.status) for f in found] == [
        ("src/a.py", None, "modified"),
        ("b.png", "c.png", "renamed"),
    ]
    first, second = found
    assert (first.additions, first.deletions, first.blob_sha) == (2, 1, OTHER)
    assert first.patch == f"@@ -1 +1 @@\n-{MARK}\n+x"
    assert second.patch is None
    # Printing one shows neither its name nor its content.
    for word in (MARK, "src/a.py", "c.png"):
        assert word not in repr(found)


@pytest.mark.parametrize(
    "names",
    [
        {"filename": "config/.env"},
        {"filename": "a.py", "status": "renamed", "previous_filename": "secrets.py"},
        {"filename": "id_rsa", "status": "renamed", "previous_filename": "a.py"},
    ],
    ids=["its name", "its old name", "its new name"],
)
async def test_the_patch_of_a_file_with_secrets_is_thrown_away(
    http_mock: respx.MockRouter, names: dict[str, str]
) -> None:
    http_mock.get(FILES).respond(200, json=[_file(**{"name": "x", **names}), _file()])
    http_mock.get(PULL).respond(200, json=_pull())

    found = await _list()

    assert isinstance(found, list)
    # The file is still listed, so the caller can say that it was skipped.
    assert [(file.path, file.patch is None) for file in found] == [
        (names["filename"], True),
        ("src/a.py", False),
    ]


async def test_all_pages_are_read_and_no_more(http_mock: respx.MockRouter) -> None:
    names = [f"f{number}.py" for number in range(250)]
    route = http_mock.get(FILES).mock(
        side_effect=[
            httpx.Response(
                200, json=[_file(name) for name in names[start : start + 100]]
            )
            for start in (0, 100, 200)
        ]
    )
    http_mock.get(PULL).respond(200, json=_pull(changed_files=250))

    found = await _list(_state(changed_files=250))

    assert isinstance(found, list)
    assert [file.path for file in found] == names
    assert [dict(c.request.url.params)["page"] for c in route.calls] == ["1", "2", "3"]


async def test_a_pull_request_without_files_has_an_empty_list(
    http_mock: respx.MockRouter,
) -> None:
    http_mock.get(PULL).respond(200, json=_pull(changed_files=0))

    assert await _list(_state(changed_files=0)) == []


async def test_too_many_files_are_not_even_asked_for(
    http_mock: respx.MockRouter,
) -> None:
    assert await _list(_state(changed_files=6), 5) == TooManyFiles(6, 5)
    # GitHub would stop after 3000 without a word.
    assert await _list(_state(changed_files=3001), 3000) == TooManyFiles(3001, 3000)
    assert not http_mock.calls


@pytest.mark.parametrize("limit", [0, -1, 3001, True, "5", None])
async def test_a_limit_that_is_none_is_refused(
    http_mock: respx.MockRouter, limit: Any
) -> None:
    with pytest.raises(ValueError, match="max_files"):
        await _list(max_files=limit)
    assert not http_mock.calls


@pytest.mark.parametrize(
    "after",
    [
        _pull(head={"sha": OTHER, "repo": _REPO}),
        _pull(base={"sha": OTHER, "repo": _REPO}),
        _pull(changed_files=3),
    ],
    ids=["pushed", "another base", "another number of files"],
)
async def test_a_push_while_the_list_is_read_makes_it_worthless(
    http_mock: respx.MockRouter, after: Any
) -> None:
    files = http_mock.get(FILES).respond(200, json=[_file("a.py"), _file("b.py")])
    pull = http_mock.get(PULL).respond(200, json=after)

    assert await _list() == PullChanged()
    # Asked AFTER the files.
    assert [call.request.url.path for call in http_mock.calls] == [
        files.calls[0].request.url.path,
        pull.calls[0].request.url.path,
    ]


@pytest.mark.parametrize(
    "listed",
    [
        [_file("a.py")],
        [_file("a.py"), _file("a.py")],
        [_file(f"{n}") for n in range(3)],
    ],
    ids=["one missing", "one twice", "one too many"],
)
async def test_a_list_of_another_length_is_not_taken_for_the_whole(
    http_mock: respx.MockRouter, listed: Any
) -> None:
    http_mock.get(FILES).respond(200, json=listed)
    http_mock.get(PULL).respond(200, json=_pull())

    with pytest.raises(GitHubUnavailableError, match="incomplete listing"):
        await _list()


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        ({"files": []}, "unexpected answer"),
        ([None], "unexpected answer"),
        ([_file("x")] * 101, "unexpected answer"),
        ([_file("")], "unexpected answer"),
        ([_file("x" * 4097)], "unexpected answer"),
        ([_file(7)], "unexpected answer"),  # type: ignore[arg-type]
        ([_file("\ud800")], "unexpected answer"),
        ([_file(patch="\ud800")], "unexpected answer"),
        ([_file(patch=[MARK])], "unexpected answer"),
        ([_file(status="stolen")], "unexpected answer"),
        ([_file(status=None)], "unexpected answer"),
        ([_file(additions=-1)], "unexpected answer"),
        ([_file(additions=2**31)], "unexpected answer"),
        ([_file(deletions=True)], "unexpected answer"),
        ([_file(sha="../x")], "unexpected answer"),
        ([_file(status="renamed")], "unexpected answer"),
        ([_file(status="copied", previous_filename=None)], "unexpected answer"),
        ([_file(f"{MARK}\n.py")], "file name"),
        ([_file(f"{MARK}\x00.py")], "file name"),
        ([_file(f"{MARK}\x1b[2J.py")], "file name"),
        ([_file(status="renamed", previous_filename=f"{MARK}\r")], "file name"),
    ],
    ids=lambda value: ascii(value)[-50:],
)
async def test_a_hostile_list_is_an_error_of_ours(
    http_mock: respx.MockRouter, listed: Any, message: str
) -> None:
    http_mock.get(FILES).respond(200, content=json.dumps(listed).encode())

    with pytest.raises(GitHubAppError, match=message) as caught:
        await _list()

    _tells_nothing(caught.value)


# --- One file -------------------------------------------------------------------------


async def test_a_file_is_found_folder_by_folder_and_read_by_its_hash(
    http_mock: respx.MockRouter,
) -> None:
    content = "x = 'ä'\r\n".encode()
    blob = _with_file(http_mock, content)

    assert await _get_file() == "x = 'ä'\r\n"

    # Nothing of the path is in any address.
    assert [call.request.url.path for call in http_mock.calls] == [
        f"/repositories/{REPOSITORY}/git/trees/{HEAD}",
        f"/repositories/{REPOSITORY}/git/trees/{'1' * 40}",
        f"/repositories/{REPOSITORY}/git/trees/{'2' * 40}",
        f"/repositories/{REPOSITORY}/git/blobs/{_blob(content)}",
    ]
    assert all(call.request.url.query == b"" for call in http_mock.calls)
    assert blob.calls[0].request.headers["accept"] == "application/vnd.github.raw+json"


async def test_an_empty_file_is_an_empty_text(http_mock: respx.MockRouter) -> None:
    _with_file(http_mock, b"")

    assert await _get_file() == ""


async def test_a_name_with_address_characters_is_only_compared(
    http_mock: respx.MockRouter,
) -> None:
    content, name = b"x", "a?ref=main&b#c%2e%2e é.py"
    _tree(http_mock, HEAD, _entry(name, "100755", "blob", _blob(content), size=1))
    http_mock.get(f"{ROOT}/git/blobs/{_blob(content)}").respond(200, content=content)

    assert await _get_file(name) == "x"


async def test_a_repository_with_longer_hashes_works_too(
    http_mock: respx.MockRouter,
) -> None:
    head, sha = "d" * 64, hashlib.sha256(b"blob 1\0x").hexdigest()
    _tree(http_mock, head, _entry("a.py", "100644", "blob", sha, size=1))
    http_mock.get(f"{ROOT}/git/blobs/{sha}").respond(200, content=b"x")

    assert await _get_file("a.py", ref=head) == "x"


@pytest.mark.parametrize(
    "entry",
    [
        # Of ``.env``, for example.
        _entry("a.py", "120000", "blob", OTHER, size=4),
        _entry("a.py", "160000", "commit", OTHER),
        _entry("a.py", "040000", "tree", OTHER),
        _entry("a.py", "777777", "blob", OTHER, size=4),
    ],
    ids=["symlink", "submodule", "folder", "unknown"],
)
async def test_what_is_no_plain_file_is_never_read(
    http_mock: respx.MockRouter, entry: Any
) -> None:
    _src_app(http_mock, entry)

    assert await _get_file() == NotText()
    assert not [c for c in http_mock.calls if "/blobs/" in c.request.url.path]


@pytest.mark.parametrize(
    ("mode", "kind"), [("120000", "blob"), ("160000", "commit"), ("100644", "blob")]
)
async def test_nothing_is_below_a_link_a_submodule_or_a_file(
    http_mock: respx.MockRouter, mode: str, kind: str
) -> None:
    root = _tree(http_mock, HEAD, _entry("src", mode, kind, OTHER))

    assert await _get_file() == Missing()
    assert root.call_count == len(http_mock.calls) == 1


@pytest.mark.parametrize("path", ["src/app/b.py", "src/app/A.py", "srv/app/a.py"])
async def test_a_path_the_commit_does_not_have_is_missing(
    http_mock: respx.MockRouter, path: str
) -> None:
    _with_file(http_mock, b"x")

    assert await _get_file(path) == Missing()


async def test_missing_is_not_said_after_half_a_list(
    http_mock: respx.MockRouter,
) -> None:
    _tree(http_mock, HEAD, _entry("b.py", "100644", "blob", OTHER), truncated=True)

    with pytest.raises(GitHubUnavailableError, match="incomplete listing"):
        await _get_file("a.py")


async def test_one_name_twice_is_no_folder_of_git(http_mock: respx.MockRouter) -> None:
    entry = _entry("a.py", "100644", "blob", OTHER, size=1)
    _tree(http_mock, HEAD, entry, {**entry, "mode": "120000"})

    with pytest.raises(GitHubUnavailableError, match="incomplete listing"):
        await _get_file("a.py")


@pytest.mark.parametrize(
    "content", [b"\xff\xfe", b"a\0b", b"\xed\xa0\x80", b"\xc0\xaf"]
)
async def test_bytes_that_are_no_text_are_not_guessed(
    http_mock: respx.MockRouter, content: bytes
) -> None:
    _with_file(http_mock, content)

    assert await _get_file() == NotText()


async def test_the_size_is_looked_at_before_reading(
    http_mock: respx.MockRouter,
) -> None:
    blob = _with_file(http_mock, b"x" * 11)

    assert await _get_file(max_bytes=10) == TooLarge()
    assert blob.call_count == 0
    assert await _get_file(max_bytes=11) == "x" * 11


class Body(httpx.AsyncByteStream):
    """An answer that arrives in pieces and counts them."""

    def __init__(
        self,
        piece: bytes,
        times: int,
        then: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._piece, self._times, self._then = piece, times, then
        self.sent = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._times):
            self.sent += 1
            yield self._piece
        if self._then is not None:
            await self._then()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("announced", [{}, {"content-length": "5"}])
async def test_reading_stops_when_there_is_more_than_was_said(
    http_mock: respx.MockRouter, announced: dict[str, str]
) -> None:
    sha = _blob(b"abcde")
    _src_app(http_mock, _entry("a.py", "100644", "blob", sha, size=5))
    body = Body(b"x" * 4, times=1000)
    http_mock.get(f"{ROOT}/git/blobs/{sha}").mock(
        return_value=httpx.Response(200, headers=announced, stream=body)
    )

    assert await _get_file(max_bytes=10) == TooLarge()
    assert body.sent == 3
    assert body.closed


async def test_an_announced_size_above_the_limit_is_enough(
    http_mock: respx.MockRouter,
) -> None:
    sha = _blob(b"abcde")
    _src_app(http_mock, _entry("a.py", "100644", "blob", sha, size=5))
    body = Body(b"x", times=1)
    http_mock.get(f"{ROOT}/git/blobs/{sha}").mock(
        return_value=httpx.Response(200, headers={"content-length": "11"}, stream=body)
    )

    assert await _get_file(max_bytes=10) == TooLarge()
    assert body.sent == 0


@pytest.mark.parametrize(
    "answer",
    [
        # Another content than the commit has, or only its beginning.
        httpx.Response(200, content=b"abcdf"),
        httpx.Response(200, content=b"abc"),
        httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Body(b"", 1)),
        httpx.Response(302, headers={"location": "https://elsewhere.test/"}),
        httpx.Response(204),
    ],
    ids=["other", "cut off", "packed", "redirect", "nothing"],
)
async def test_only_the_content_of_the_commit_is_accepted(
    http_mock: respx.MockRouter, answer: httpx.Response
) -> None:
    sha = _blob(b"abcde")
    _src_app(http_mock, _entry("a.py", "100644", "blob", sha, size=5))
    route = http_mock.get(f"{ROOT}/git/blobs/{sha}").mock(return_value=answer)

    with pytest.raises(GitHubUnavailableError, match="unexpected answer"):
        await _get_file()
    assert route.call_count == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"tree": [], "truncated": None},
        {"tree": None, "truncated": False},
        {"truncated": False},
        {
            "tree": [_entry("a.py", "100644", "blob", "x/../y", size=1)],
            "truncated": False,
        },
        {
            "tree": [_entry("a.py", "100644", "blob", OTHER, size=-1)],
            "truncated": False,
        },
        {
            "tree": [_entry("a.py", "100644", "blob", OTHER, size="1")],
            "truncated": False,
        },
        # A file without a size.
        {"tree": [_entry("a.py", "100644", "blob", OTHER)], "truncated": False},
        {"tree": [_entry("a.py", 100644, "blob", OTHER, size=1)], "truncated": False},  # type: ignore[arg-type]
    ],
    ids=lambda answer: str(answer)[-50:],
)
async def test_a_folder_list_of_another_shape_is_an_error_of_ours(
    http_mock: respx.MockRouter, answer: Any
) -> None:
    http_mock.get(f"{ROOT}/git/trees/{HEAD}").respond(200, json=answer)

    with pytest.raises(GitHubUnavailableError, match="unexpected answer"):
        await _get_file("a.py")


@pytest.mark.parametrize(
    "path",
    [".env", "config/.env.production", "deploy/server.pem", "id_rsa", "secrets.py"],
)
async def test_a_file_with_secrets_is_refused_here_too(
    http_mock: respx.MockRouter, path: str
) -> None:
    with pytest.raises(ValueError, match="may hold secrets") as caught:
        await _get_file(path)

    assert path not in str(caught.value)
    assert not http_mock.calls


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../b.py",
        "a//b",
        "a/",
        "a\\b",
        "a\n",
        ".git/config",
        7,
    ],
)
async def test_a_path_that_leads_elsewhere_is_refused(
    http_mock: respx.MockRouter, path: Any
) -> None:
    with pytest.raises(ValueError, match="not a path inside"):
        await _get_file(path)
    assert not http_mock.calls


@pytest.mark.parametrize("ref", ["main", "", HEAD[:7], HEAD + "\n", f"{HEAD}/x", None])
async def test_only_the_hash_of_a_commit_is_a_ref(
    http_mock: respx.MockRouter, ref: Any
) -> None:
    with pytest.raises(ValueError, match="hash of a commit"):
        await _get_file(ref=ref)
    assert not http_mock.calls


@pytest.mark.parametrize("limit", [0, -1, True, "5", None])
async def test_reading_needs_a_limit(http_mock: respx.MockRouter, limit: Any) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        await _get_file(max_bytes=limit)
    assert not http_mock.calls


# --- When it goes wrong ---------------------------------------------------------------


def _tells_nothing(error: GitHubAppError, logs: object = "") -> None:
    """No link to the library's exception, which holds the request, and none
    of what we sent or got."""
    assert error.__cause__ is None
    assert error.__context__ is None
    # Lines of this test file are in the traceback, so only of the error.
    shown = "".join(traceback.format_exception_only(error)) + repr(error) + repr(logs)
    for secret in (DUMMY_TOKEN, MARK, "a.py", API, HEAD):
        assert secret not in shown


_LIMITED = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}
_ELSEWHERE = {"location": "https://elsewhere.test/"}

_FAILURES: list[Any] = [
    (httpx.Response(401), GitHubAppAuthenticationError, None),
    (httpx.Response(403), InstallationAccessDeniedError, 403),
    (httpx.Response(404), InstallationAccessDeniedError, 404),
    (httpx.Response(410), InstallationAccessDeniedError, 410),
    (httpx.Response(422), InstallationAccessDeniedError, 422),
    (httpx.Response(409), GitHubUnavailableError, None),
    (httpx.Response(403, headers=_LIMITED), GitHubUnavailableError, None),
    (httpx.Response(429), GitHubUnavailableError, None),
    (httpx.Response(429, headers={"retry-after": "7"}), GitHubUnavailableError, 7),
    # Not a number of seconds.
    (httpx.Response(429, headers={"retry-after": MARK}), GitHubUnavailableError, None),
    (httpx.Response(500), GitHubUnavailableError, None),
    (httpx.Response(503), GitHubUnavailableError, None),
    (httpx.Response(301, headers=_ELSEWHERE), GitHubUnavailableError, None),
    (httpx.Response(307, headers=_ELSEWHERE), GitHubUnavailableError, None),
    (httpx.ReadTimeout(MARK), GitHubUnavailableError, None),
    (httpx.ConnectError(MARK), GitHubUnavailableError, None),
]


@pytest.mark.parametrize("what", ["pull", "files", "folder", "file"])
@pytest.mark.parametrize(
    ("answer", "error", "detail"),
    _FAILURES,
    ids=lambda value: str(getattr(value, "status_code", value)),
)
async def test_every_failure_is_one_of_our_errors_after_one_request(
    http_mock: respx.MockRouter,
    answer: httpx.Response | Exception,
    error: type[GitHubAppError],
    detail: int | None,
    what: str,
) -> None:
    if isinstance(answer, httpx.Response) and answer.status_code >= 400:
        answer = httpx.Response(
            answer.status_code, headers=answer.headers, json={"message": MARK}
        )
    sha = _blob(b"x")
    if what == "file":
        _tree(http_mock, HEAD, _entry("a.py", "100644", "blob", sha, size=1))
    calls: dict[str, tuple[str, Callable[[], Awaitable[object]]]] = {
        "pull": (PULL, _get_pull),
        "files": (FILES, _list),
        "folder": (f"{ROOT}/git/trees/{HEAD}", lambda: _get_file("a.py")),
        "file": (f"{ROOT}/git/blobs/{sha}", lambda: _get_file("a.py")),
    }
    url, call = calls[what]
    # With a list the router would fail on a second request.
    route = http_mock.get(url).mock(side_effect=[answer])

    with capture_logs() as logs, pytest.raises(GitHubAppError) as caught:
        await call()

    assert type(caught.value) is error
    if isinstance(caught.value, InstallationAccessDeniedError):
        assert (caught.value.installation_id, caught.value.status_code) == (42, detail)
    elif isinstance(caught.value, GitHubUnavailableError) and detail is not None:
        assert caught.value.retry_after_seconds == detail
    assert route.call_count == 1
    _tells_nothing(caught.value, logs)


@pytest.mark.parametrize(
    ("status", "packed"),
    [
        (200, True),
        *((s, p) for s in (302, 401, 403, 404, 429, 500) for p in (True, False)),
    ],
)
async def test_nothing_is_read_of_an_answer_that_is_not_wanted(
    http_mock: respx.MockRouter, status: int, packed: bool
) -> None:
    # Without an end, and unpacked much larger still.
    body = Body(gzip.compress(b"x" * 1_000_000) if packed else b"x" * 1000, 10**9)
    headers = {"content-encoding": "gzip"} if packed else {}
    http_mock.get(PULL).mock(
        return_value=httpx.Response(status, headers=headers, stream=body)
    )

    with pytest.raises(GitHubAppError) as caught:
        await _get_pull()

    # Only a 403 is looked into: a limit may say so nowhere else. And not for long.
    assert body.sent <= (5 if status == 403 else 0)
    assert body.closed
    _tells_nothing(caught.value)


@pytest.mark.parametrize(
    ("status", "headers", "seconds"),
    [
        (403, {"retry-after": "7"}, 7),
        (429, {"retry-after": "9" * 11}, None),
        (429, {"retry-after": "-5"}, None),
        (429, {"x-ratelimit-reset": "1000"}, 0),
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": MARK}, None),
    ],
)
async def test_how_long_to_wait_is_only_taken_from_a_usable_number(
    http_mock: respx.MockRouter,
    status: int,
    headers: dict[str, str],
    seconds: int | None,
) -> None:
    http_mock.get(PULL).respond(status, headers=headers)

    with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
        await _get_pull()

    assert caught.value.retry_after_seconds == seconds


async def test_a_connection_that_breaks_while_reading_is_no_half_file(
    http_mock: respx.MockRouter,
) -> None:
    async def breaks() -> None:
        raise httpx.ReadError(MARK)

    body = Body(b"{", times=1, then=breaks)
    http_mock.get(PULL).mock(return_value=httpx.Response(200, stream=body))

    with pytest.raises(GitHubUnavailableError, match="network error") as caught:
        await _get_pull()

    _tells_nothing(caught.value)
    assert body.closed


async def test_an_answer_that_never_ends_is_given_up(
    http_mock: respx.MockRouter,
) -> None:
    async def nothing_more() -> None:
        await asyncio.Event().wait()

    body = Body(b"{", times=1, then=nothing_more)
    http_mock.get(PULL).mock(return_value=httpx.Response(200, stream=body))

    with pytest.raises(GitHubUnavailableError, match="timeout") as caught:
        await GitHubPulls(answer_timeout_seconds=0.05).get_pull(
            _token(),
            github_repository_id=REPOSITORY,
            number=NUMBER,
            still_allowed=_yes,
        )

    _tells_nothing(caught.value)
    assert body.closed


async def test_permission_is_asked_before_every_single_request(
    http_mock: respx.MockRouter,
) -> None:
    """A list with three pages: after the first one it has ended."""
    page = [_file(f"f{n}.py") for n in range(100)]
    pages = http_mock.get(url__startswith=f"{PULL}/files").respond(200, json=page)
    answers = [True, False]

    async def still_allowed() -> bool:
        return answers.pop(0)

    with pytest.raises(PermissionEndedError):
        await GitHubPulls().list_files(
            _token(),
            github_repository_id=REPOSITORY,
            number=NUMBER,
            pull=_state(changed_files=250),
            max_files=300,
            still_allowed=still_allowed,
        )

    assert (len(pages.calls), len(http_mock.calls), answers) == (1, 1, [])
