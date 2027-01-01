"""No request may send more than a little. Only the webhook counts for itself."""

import io
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import Message, Receive, Scope, Send

from app.core.body_limit import MAX_BODY_BYTES, BodyLimitMiddleware
from app.core.config import Settings
from app.core.logging import configure_logging
from app.main import create_app
from support.isolation import served_routes

SettingsFactory = Callable[..., Settings]
WEBHOOK = "/webhooks/github"
CONSENT = "/api/v1/repos/1/consent"
MARK = "leak-marker"


class Inner:
    """An app that reads the whole body and says how long it was."""

    def __init__(self, *, hides_errors: bool = False, starts_first: bool = False):
        self.calls = 0
        self._hides_errors = hides_errors
        self._starts_first = starts_first

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        if self._starts_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        size, more = 0, True
        try:
            while more:
                message = await receive()
                size += len(message.get("body", b""))
                more = message.get("more_body", False)
        except Exception:
            if not self._hides_errors:
                raise
            # What FastAPI does with any error while it reads.
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"bad"})
            return
        if not self._starts_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": str(size).encode()})


class Call:
    def __init__(self, *pieces: bytes) -> None:
        self.pieces = list(pieces)
        self.received = 0
        self.sent: list[Message] = []

    async def receive(self) -> Message:
        if self.received == len(self.pieces):
            return {"type": "http.disconnect"}
        body = self.pieces[self.received]
        self.received += 1
        more = self.received < len(self.pieces)
        return {"type": "http.request", "body": body, "more_body": more}

    async def send(self, message: Message) -> None:
        self.sent.append(message)

    async def to(
        self,
        app: Any,
        *,
        path: str = "/x",
        headers: tuple[tuple[bytes, bytes], ...] = (),
        kind: str = "http",
        root_path: str = "",
    ) -> tuple[int, bytes]:
        scope = {
            "type": kind,
            "path": path,
            "root_path": root_path,
            "headers": list(headers),
            "state": {"request_id": "the-id"},
        }
        await app(scope, self.receive, self.send)
        starts = [one["status"] for one in self.sent if one["type"].endswith("start")]
        assert len(starts) == 1
        return starts[0], b"".join(one.get("body", b"") for one in self.sent)


def limited(inner: Inner) -> BodyLimitMiddleware:
    return BodyLimitMiddleware(inner, limit=10, counted_elsewhere={"/big"})


REFUSED = {
    "error": {
        "code": "payload_too_large",
        "message": "The request body is too large.",
        "request_id": "the-id",
    }
}


async def test_up_to_the_limit_the_body_arrives_as_it_was() -> None:
    call = Call(b"12345", b"67890")
    assert await call.to(limited(Inner())) == (200, b"10")
    call = Call(b"1" * 10)
    headers = ((b"content-length", b"010"),)
    assert await call.to(limited(Inner()), headers=headers) == (200, b"10")


@pytest.mark.parametrize("value", [b"11", b"0000011", b"9" * 5_000])
async def test_an_announced_size_is_refused_before_anything_is_read(
    value: bytes,
) -> None:
    inner, call = Inner(), Call(b"1")
    headers = ((b"x-other", b"1"), (b"Content-Length", value))
    status, body = await call.to(limited(inner), headers=headers)
    assert (status, json.loads(body)) == (413, REFUSED)
    assert (inner.calls, call.received) == (0, 0)


@pytest.mark.parametrize("value", [b"", b"-1", b"1.5", b"ten", b"+1", b"\xb2"])
async def test_a_size_that_is_no_number(value: bytes) -> None:
    inner, call = Inner(), Call(b"1")
    headers = ((b"content-length", value),)
    status, body = await call.to(limited(inner), headers=headers)
    assert status == 400
    assert json.loads(body)["error"]["code"] == "bad_request"
    assert inner.calls == 0


@pytest.mark.parametrize("hides_errors", [True, False])
@pytest.mark.parametrize("headers", [(), ((b"content-length", b"3"),)])
async def test_what_really_arrives_is_counted(
    headers: tuple[tuple[bytes, bytes], ...], hides_errors: bool
) -> None:
    """Without an announcement, or with a wrong one. The rest is not even read."""
    call = Call(b"123456", b"123456", b"never", b"never")
    inner = Inner(hides_errors=hides_errors)
    status, body = await call.to(limited(inner), headers=headers)
    assert (status, json.loads(body)) == (413, REFUSED)
    assert call.received == 2


async def test_an_answer_that_has_begun_is_not_followed_by_another_one() -> None:
    call = Call(b"1" * 11)
    with pytest.raises(Exception, match="^$"):
        await call.to(limited(Inner(starts_first=True)))
    assert [one["type"] for one in call.sent] == ["http.response.start"]


async def test_somebody_who_hangs_up_has_sent_nothing() -> None:
    assert await Call().to(limited(Inner())) == (200, b"0")


async def test_other_errors_go_through() -> None:
    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        raise LookupError

    with pytest.raises(LookupError):
        await Call().to(BodyLimitMiddleware(broken))


async def test_only_the_exact_path_counts_for_itself() -> None:
    headers = ((b"content-length", b"11"),)
    call = Call(b"1" * 11)
    assert await call.to(limited(Inner()), path="/big", headers=headers) == (200, b"11")
    for path in ("/big/", "/big/x", "/BIG", "//big"):
        call = Call(b"1" * 11)
        assert (await call.to(limited(Inner()), path=path))[0] == 413


async def test_under_a_prefix_the_paths_mean_the_same() -> None:
    """Served under ``/sage`` the path of a request has the prefix in front."""
    app = limited(Inner())
    for path, expected in (("/sage/big", 200), ("/big", 200), ("/sage/x/big", 413)):
        call = Call(b"1" * 11)
        status, _ = await call.to(app, path=path, root_path="/sage")
        assert status == expected, path


async def test_what_is_no_request_is_left_alone() -> None:
    call = Call(b"1" * 11)
    assert (await call.to(limited(Inner()), kind="websocket"))[0] == 200


# --- In the app -----------------------------------------------------------------------


@pytest.fixture
def app(make_settings: SettingsFactory) -> FastAPI:
    return create_app(make_settings())


async def ask(
    app: FastAPI, path: str, content: bytes | AsyncIterator[bytes]
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(
            "POST", path, content=content, headers={"content-type": "application/json"}
        )


async def in_pieces(size: int) -> AsyncIterator[bytes]:
    for _ in range(size // 1_000 + 1):
        yield (MARK * 100)[:1_000].encode()


@pytest.mark.parametrize("path", [CONSENT, "/auth/logout", "/nowhere"])
async def test_a_large_body_is_refused_in_our_words_and_not_logged(
    app: FastAPI, path: str
) -> None:
    lines = io.StringIO()
    configure_logging("INFO", "json", stream=lines)
    answer = await ask(app, path, MARK.encode() * 10_000)
    assert answer.status_code == 413
    assert answer.json()["error"]["code"] == "payload_too_large"
    request_id = answer.headers["x-request-id"]
    assert answer.json()["error"]["request_id"] == request_id
    assert answer.headers["cache-control"] == "no-store"
    # The one line of every request is there, with the real status.
    finished = [json.loads(line) for line in lines.getvalue().splitlines()][-1]
    assert (finished["event"], finished["status"]) == ("request_finished", 413)
    assert MARK not in lines.getvalue()


async def test_fastapi_makes_nothing_else_of_it(app: FastAPI) -> None:
    """A route with a body: FastAPI reads it, before anybody is asked who they are."""
    answer = await ask(app, CONSENT, in_pieces(MAX_BODY_BYTES))
    assert answer.status_code == 413
    assert answer.json()["error"]["code"] == "payload_too_large"


def test_only_the_webhook_is_left_out_and_it_exists(app: FastAPI) -> None:
    # The first one stands outside: that is the one that logs.
    *_, ours = app.user_middleware
    assert getattr(ours.cls, "__name__", "") == "BodyLimitMiddleware"
    assert ours.kwargs == {"counted_elsewhere": {WEBHOOK}}
    assert ("POST", WEBHOOK) in served_routes(app)
