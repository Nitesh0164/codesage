"""Sign in with GitHub: the two halves of one sign-in.

    start()   called by GET /auth/github/login
              -> where to send the browser, and a value for its cookie

    finish()  called by GET /auth/github/callback
              -> where to send the browser next, and whether it worked

This service ends at "GitHub confirmed who this is". What is then written
down (the user, the encrypted tokens, the session) is the job of a
``LoginCompletion``, handed in from outside: ``app.services.accounts``.
This module therefore knows GitHub and Redis, but not the database.

Never logged, never returned to the browser as data: the authorization
code, the state, the cookie values, the PKCE verifier, the client secret
and every token. Log lines hold the GitHub user id (a public number) and a
fixed word for the outcome. The new session token leaves this service in
one place only: ``LoginResult.session``, which the route puts into a cookie.
"""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

import structlog

from app.auth.pkce import code_challenge
from app.auth.redirects import join_origin, safe_next_path
from app.auth.state_store import OAuthStateStore
from app.core.clock import Clock, utc_now
from app.core.errors import ServiceUnavailableError
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    OAuthExchangeError,
)
from app.github.oauth import (
    GitHubOAuthClient,
    GitHubUser,
    UserTokens,
    build_authorize_url,
)

log = structlog.get_logger(__name__)

# Where the browser lands when a sign-in did not work. The frontend shows a
# message for the fixed word in `error`.
FAILURE_PATH = "/login"

# GitHub's codes are 20 characters today. The shape is checked so that
# nothing unexpected is forwarded to GitHub.
_CODE = re.compile(r"[A-Za-z0-9_.~-]{1,256}")


class LoginFailure(StrEnum):
    """Every way a sign-in can fail, as the browser is told."""

    # Unknown, expired or used state, or not the browser that started it.
    STATE_INVALID = "state_invalid"
    # The visitor pressed "Cancel" at GitHub.
    ACCESS_DENIED = "access_denied"
    # GitHub reported an error or refused the code.
    GITHUB_ERROR = "github_error"
    # GitHub or Redis could not be reached. Trying again may work.
    UNAVAILABLE = "unavailable"
    # Nobody new gets in at the moment.
    SIGNUPS_CLOSED = "signups_closed"


class SignupsClosedError(Exception):
    """Raised by the completion for somebody who has never signed in. Nothing was
    stored. Nobody is told why it is closed."""


@dataclass(frozen=True)
class LoginStart:
    authorize_url: str
    browser_nonce: str

    def __repr__(self) -> str:
        return "LoginStart([hidden])"


@dataclass(frozen=True)
class NewSession:
    """A session that was just created: the value for the browser's cookie."""

    token: str = field(repr=False)
    max_age_seconds: int


@dataclass(frozen=True)
class LoginResult:
    redirect_url: str
    failure: LoginFailure | None = None
    # Set exactly when the sign-in worked.
    session: NewSession | None = None


class LoginCompletion(Protocol):
    """Writes a confirmed sign-in down and returns the new session.

    ``previous_session`` is the session cookie the browser already had, if
    any; that session ends with this sign-in.
    """

    async def __call__(
        self, user: GitHubUser, tokens: UserTokens, previous_session: str | None
    ) -> NewSession: ...


class GitHubLoginService:
    def __init__(
        self,
        *,
        client_id: str,
        base_url: str,
        callback_url: str,
        states: OAuthStateStore,
        oauth: GitHubOAuthClient,
        complete: LoginCompletion,
        clock: Clock = utc_now,
    ) -> None:
        self._client_id = client_id
        self._base_url = base_url
        self._callback_url = callback_url
        self._states = states
        self._oauth = oauth
        self._complete = complete
        self._clock = clock

    async def start(self, next_raw: str | None) -> LoginStart:
        next_path = safe_next_path(next_raw)
        problem: str | None = None
        issued = None
        try:
            issued = await self._states.issue(next_path)
        except Exception as exc:
            problem = type(exc).__name__
        if issued is None:
            # Without a remembered state no callback could be trusted.
            log.error("github_login_unavailable", step="start", error_type=problem)
            raise ServiceUnavailableError("Sign-in is temporarily unavailable.")
        log.info("github_login_started", next_is_default=next_path == "/")
        return LoginStart(
            authorize_url=build_authorize_url(
                client_id=self._client_id,
                # From the settings. Exactly the URL registered at GitHub.
                redirect_uri=self._callback_url,
                state=issued.state,
                code_challenge=code_challenge(issued.code_verifier),
            ),
            browser_nonce=issued.browser_nonce,
        )

    async def finish(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None,
        browser_nonce: str | None,
        previous_session: str | None = None,
    ) -> LoginResult:
        # 1. The state first, and it is used up whatever follows.
        try:
            pending = await self._states.consume(state, browser_nonce)
        except Exception as exc:
            return self._failed(
                LoginFailure.UNAVAILABLE, step="state", error_type=type(exc).__name__
            )
        if pending is None:
            return self._failed(LoginFailure.STATE_INVALID, step="state")

        # 2. GitHub may come back with an error instead of a code. Only
        #    whether it is "access_denied" is used; its text is not.
        if error is not None:
            denied = error == "access_denied"
            return self._failed(
                LoginFailure.ACCESS_DENIED if denied else LoginFailure.GITHUB_ERROR,
                step="authorize",
            )
        if code is None or not _CODE.fullmatch(code):
            return self._failed(LoginFailure.GITHUB_ERROR, step="authorize")

        # 3. Code -> tokens -> profile. Server to server.
        failure: LoginFailure | None = None
        fields: dict[str, object] = {}
        user: GitHubUser | None = None
        granted: NewSession | None = None
        try:
            tokens = await self._oauth.exchange_code(
                code=code,
                redirect_uri=self._callback_url,
                code_verifier=pending.code_verifier,
                now=self._clock(),
            )
            fields["step"] = "profile"
            user = await self._oauth.get_user(tokens.access_token)
            fields["step"] = "complete"
            granted = await self._complete(user, tokens, previous_session)
        except SignupsClosedError:
            # Not even the id: nothing is kept about somebody who was sent away.
            failure = LoginFailure.SIGNUPS_CLOSED
        except OAuthExchangeError as exc:
            failure = LoginFailure.GITHUB_ERROR
            fields = {
                "step": "exchange",
                "reason": exc.reason,
                "configuration_problem": exc.configuration_problem,
            }
        except GitHubUnavailableError as exc:
            failure = LoginFailure.UNAVAILABLE
            fields = {"step": fields.get("step", "exchange"), "reason": exc.reason}
        except GitHubAppError as exc:
            failure = LoginFailure.GITHUB_ERROR
            fields = {
                "step": fields.get("step", "exchange"),
                "error_type": type(exc).__name__,
            }
        except Exception as exc:
            # Writing the sign-in down failed (the database, most likely).
            # Everything was rolled back; trying again may work. Only the
            # class name is kept: a driver's message may quote details.
            failure = LoginFailure.UNAVAILABLE
            fields = {
                "step": fields.get("step", "exchange"),
                "error_type": type(exc).__name__,
            }
        if failure is not None or user is None or granted is None:
            return self._failed(failure or LoginFailure.GITHUB_ERROR, **fields)

        # The id is a public number. The login name is not logged.
        log.info("github_login_verified", github_user_id=user.id)
        return LoginResult(
            redirect_url=join_origin(self._base_url, pending.next_path),
            session=granted,
        )

    def _failed(self, failure: LoginFailure, **fields: object) -> LoginResult:
        level = log.error if fields.get("configuration_problem") else log.warning
        level("github_login_failed", outcome=failure.value, **fields)
        return LoginResult(
            redirect_url=f"{self._base_url}{FAILURE_PATH}?error={failure.value}",
            failure=failure,
        )
