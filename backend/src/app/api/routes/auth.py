"""Sign-in and sign-out.

    GET  /auth/github/login     -> 302 to GitHub, and a short-lived cookie
    GET  /auth/github/callback  -> 302 back into the app (or to
                                   /login?error=...); the short-lived cookie
                                   is gone, and after a successful sign-in
                                   the session cookie is set
    POST /auth/logout           -> 204, session ended, session cookie gone

None of them answers with a page or with data.

Two cookies, both HttpOnly:

- the sign-in cookie marks "the browser that started this sign-in" for ten
  minutes (see ``app.auth.state_store``);
- the session cookie holds the session token (see
  ``app.auth.session_tokens``). The database has only its hash.

The callback URL holds the one-time code and the state. They are read from
the query string here and go nowhere else: the request log has no query
strings, and the two headers below keep browsers and proxies from storing
the URL or passing it on.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import RedirectResponse

from app.api.deps import (
    SessionCookie,
    StateCookie,
    get_login_service,
    get_optional_user,
    get_session_cookie,
    get_session_service,
    get_state_cookie,
)
from app.api.rate_limits import (
    limit_sign_in,
    limit_sign_in_callback,
    limit_user,
)
from app.auth.state_store import STATE_TTL
from app.core.config import OAUTH_CALLBACK_PATH
from app.services.login import GitHubLoginService
from app.services.sessions import SessionService, SignedInUser

router = APIRouter(tags=["auth"])

_NO_TRACES = {
    # Never keep a copy of this answer (its Location has the state in it).
    "Cache-Control": "no-store",
    # Never tell the next page which URL the browser came from.
    "Referrer-Policy": "no-referrer",
}


def _redirect(url: str) -> RedirectResponse:
    # 302 on purpose: the browser follows it with a plain GET.
    return RedirectResponse(url, status_code=status.HTTP_302_FOUND, headers=_NO_TRACES)


@router.get(
    "/auth/github/login",
    status_code=status.HTTP_302_FOUND,
    dependencies=[Depends(limit_sign_in)],
)
async def github_login(
    request: Request,
    service: Annotated[GitHubLoginService, Depends(get_login_service)],
    cookie: Annotated[StateCookie, Depends(get_state_cookie)],
) -> RedirectResponse:
    # Read by hand instead of as a typed parameter: a broken `next` is not
    # an error to report, it is replaced by "/".
    started = await service.start(request.query_params.get("next"))
    response = _redirect(started.authorize_url)
    response.set_cookie(
        cookie.name,
        started.browser_nonce,
        max_age=int(STATE_TTL.total_seconds()),
        path="/",
        # HttpOnly: no script on the page can read it.
        httponly=True,
        secure=cookie.secure,
        # Lax, not Strict: the callback is a navigation that starts at
        # github.com, and Strict would not send the cookie along with it.
        samesite="lax",
    )
    return response


@router.get(
    OAUTH_CALLBACK_PATH,
    status_code=status.HTTP_302_FOUND,
    dependencies=[Depends(limit_sign_in_callback)],
)
async def github_callback(
    request: Request,
    service: Annotated[GitHubLoginService, Depends(get_login_service)],
    cookie: Annotated[StateCookie, Depends(get_state_cookie)],
    session_cookie: Annotated[SessionCookie, Depends(get_session_cookie)],
) -> RedirectResponse:
    query = request.query_params
    result = await service.finish(
        code=query.get("code"),
        state=query.get("state"),
        error=query.get("error"),
        browser_nonce=request.cookies.get(cookie.name),
        # The session this browser already has, if any. It ends when the
        # new one begins.
        previous_session=request.cookies.get(session_cookie.name),
    )
    response = _redirect(result.redirect_url)
    # Used up, like the state it belonged to.
    response.delete_cookie(
        cookie.name, path="/", httponly=True, secure=cookie.secure, samesite="lax"
    )
    if result.session is not None:
        response.set_cookie(
            session_cookie.name,
            result.session.token,
            # The browser drops the cookie when the session ends anyway.
            max_age=result.session.max_age_seconds,
            path="/",
            httponly=True,
            secure=session_cookie.secure,
            # Lax: sent when the user follows a link to CodeSage, not on
            # requests that another site makes in the background.
            samesite="lax",
        )
    return response


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(limit_user)],
)
async def logout(
    request: Request,
    service: Annotated[SessionService, Depends(get_session_service)],
    session_cookie: Annotated[SessionCookie, Depends(get_session_cookie)],
    # Resolving the user is what runs the CSRF check (see deps): a request
    # with a valid session but without the CSRF token never gets here.
    user: Annotated[SignedInUser | None, Depends(get_optional_user)],
) -> Response:
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_TRACES)
    if user is None:
        # Nothing to end. The cookie is deliberately NOT cleared here: this
        # branch is also what a forged request from another site reaches
        # (its cookie is not sent along), and that must not be able to
        # sign anybody out, not even by deleting a cookie.
        return response
    await service.sign_out(request.cookies.get(session_cookie.name))
    response.delete_cookie(
        session_cookie.name,
        path="/",
        httponly=True,
        secure=session_cookie.secure,
        samesite="lax",
    )
    return response
