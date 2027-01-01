"""What a confirmed sign-in leaves behind: a user, stored tokens, a session.

``LoginRecorder`` is the completion step of ``GitHubLoginService``. GitHub
has confirmed who is signing in; this writes it down, in ONE transaction:

    1. create the user, or refresh the labels of the existing one
       (this locks the user's row until the commit). Somebody new is only
       stored while ``signups_enabled`` is on, or as an administrator
    2. store the GitHub tokens, encrypted
    3. end the session this browser had before, if any
    4. create the new session
    5. end the user's oldest sessions beyond the limit

Step 1 also notes that the user's repository access should be synced (see
``app.services.access_sync``). After the commit the sync job is queued.

All five or none: a failure anywhere rolls everything back, the sign-in
fails, and the browser gets no cookie. There is never a user without
tokens or a session without a user.

Why the switch is asked AFTER the user was created (1): only the insert knows for
certain whether somebody is new, also if two sign-ins run at once. If the answer is no,
everything is rolled back, and the user was never there.

Why the old session is ended (3): a sign-in always gets a brand-new token
(no session fixation), and a browser that switches accounts does not leave
the first account's session valid behind it.

Why the limit (5) is safe under concurrency: step 1 locks the user's row,
so two sign-ins of the same user run one after the other from there on.
The second one counts the first one's session.
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.session_tokens import (
    is_well_formed,
    new_session_token,
    session_token_hash,
)
from app.auth.state_store import OAuthStateStore
from app.auth.token_cipher import TokenCipher
from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.github.oauth import GitHubOAuthClient, GitHubUser, UserTokens
from app.repositories import sessions, user_credentials, users
from app.repositories.app_settings import new_users_allowed
from app.repositories.context import SystemContext
from app.repositories.users import GitHubProfile
from app.services.credentials import encrypt_tokens
from app.services.login import GitHubLoginService, NewSession, SignupsClosedError

log = structlog.get_logger(__name__)

SIGN_IN = SystemContext("github_sign_in")

# Called with the user's id after a sign-in was stored: "sync this user's
# repository access now". True if a job was queued.
RequestAccessSync = Callable[[int], Awaitable[bool]]

# One person, a handful of browsers and devices. The oldest session is ended
# when an eleventh is created.
MAX_SESSIONS_PER_USER = 10


class LoginRecorder:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        cipher: TokenCipher,
        *,
        max_age: timedelta,
        max_sessions: int = MAX_SESSIONS_PER_USER,
        admin_github_ids: frozenset[int] = frozenset(),
        request_access_sync: RequestAccessSync | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._cipher = cipher
        self._max_age = max_age
        self._max_sessions = max_sessions
        # They get in also if nobody new does. Otherwise an administrator who has
        # never signed in could not open it again.
        self._admins = admin_github_ids
        self._request_access_sync = request_access_sync
        self._clock = clock

    async def __call__(
        self, user: GitHubUser, tokens: UserTokens, previous_session: str | None
    ) -> NewSession:
        now = self._clock()
        # Always a new random token: never one the browser brought along.
        token = new_session_token()
        profile = GitHubProfile(
            github_user_id=user.id,
            login=user.login,
            name=user.name,
            avatar_url=user.avatar_url,
        )
        # `session.begin()` commits when the block is left and rolls back
        # when an exception leaves it.
        async with self._sessions() as session, session.begin():
            user_id, created = await users.upsert_github_user(
                session, SIGN_IN, profile, now
            )
            if (
                created
                and user.id not in self._admins
                and not await new_users_allowed(session, SIGN_IN)
            ):
                raise SignupsClosedError()
            await user_credentials.save_credential(
                session, SIGN_IN, encrypt_tokens(self._cipher, user_id, tokens)
            )
            if previous_session is not None and is_well_formed(previous_session):
                await sessions.revoke_session(
                    session, SIGN_IN, session_token_hash(previous_session), now
                )
            await sessions.create_session(
                session,
                SIGN_IN,
                user_id,
                session_token_hash(token),
                now,
                now + self._max_age,
            )
            ended = await sessions.revoke_sessions_over_limit(
                session, SIGN_IN, user_id, self._max_sessions, now
            )
        # After the commit. Ids and counts; no name, no token.
        log.info(
            "user_signed_in",
            user_id=user_id,
            github_user_id=user.id,
            new_user=created,
            refreshable=tokens.refresh_token is not None,
            ended_over_limit=ended,
        )
        await self._start_access_sync(user_id)
        return NewSession(
            token=token, max_age_seconds=int(self._max_age.total_seconds())
        )

    async def _start_access_sync(self, user_id: int) -> None:
        """Queue the user's access sync, so it starts within a second.

        The sign-in is already stored, and with it the REQUEST for a sync
        (``users.upsert_github_user`` wrote it in the same transaction).
        This call only saves waiting: if the queue cannot be reached, the
        worker finds the request in the database within a minute. So a
        failure here is logged and never fails the sign-in.
        """
        if self._request_access_sync is None:
            return
        problem: str | None = None
        try:
            await self._request_access_sync(user_id)
        except Exception as exc:
            # Only the type: a driver's message may quote connection details.
            problem = type(exc).__name__
        if problem is not None:
            log.warning("access_sync_not_queued", user_id=user_id, error_type=problem)


def build_login_service(
    settings: Settings,
    redis: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    request_access_sync: RequestAccessSync | None = None,
) -> GitHubLoginService | None:
    """The sign-in service, or ``None`` if a setting it needs is missing:
    client id, client secret, or a key to encrypt the stored tokens with. A
    sign-in that could not store its tokens safely does not happen at all.
    """
    keys = settings.encryption_keys()
    if (
        settings.github_app_client_id is None
        or settings.github_app_client_secret is None
        or not keys
    ):
        return None
    return GitHubLoginService(
        client_id=settings.github_app_client_id,
        base_url=settings.app_base_url,
        callback_url=settings.oauth_callback_url,
        states=OAuthStateStore(redis),
        oauth=GitHubOAuthClient(
            settings.github_app_client_id, settings.github_app_client_secret
        ),
        complete=LoginRecorder(
            session_factory,
            TokenCipher(keys),
            max_age=timedelta(hours=settings.session_max_age_hours),
            admin_github_ids=settings.admin_ids(),
            request_access_sync=request_access_sync,
        ),
    )
