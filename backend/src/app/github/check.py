"""Manual check of the real GitHub App: ``uv run poe github-check``.

Run by the developer, never by the tests. It uses the real settings and
makes three read-only calls plus one token request:

    1. sign an App JWT with the private key
    2. GET /app                  -> the App's name (proves key + client id)
    3. GET /app/installations    -> who installed it
    4. request an installation token for the first installation, twice
       (the second answer must come from the Redis cache)

It prints names, ids, permission names and expiry times. It never prints
the JWT, the token or anything about the key except its size.

Before that it says whether "Sign in with GitHub" is configured and which
callback URL must be registered at GitHub. The client secret is never shown.
"""

import asyncio
import sys

from pydantic import ValidationError

from app.core.clock import utc_now
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.redis_client import create_redis
from app.github.app_auth import build_github_app_auth
from app.github.errors import GitHubAppError


def _print(line: str = "") -> None:
    sys.stdout.write(line + "\n")


async def run() -> int:
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        return 1
    configure_logging("WARNING", settings.log_format)
    _print_sign_in(settings)

    redis = create_redis(settings)
    try:
        try:
            auth = build_github_app_auth(settings, redis)
            if auth is None:
                _print(
                    "The GitHub App is not configured. Set GITHUB_APP_CLIENT_ID "
                    "and GITHUB_APP_PRIVATE_KEY_PATH in .env."
                )
                return 2
            _print("1. Private key loaded and App JWT signed.")

            app_info = await auth.client.get_app(auth.create_jwt())
            _print(f"2. GitHub accepted the JWT. App: {app_info.name}")
            _print(f"   App slug: {app_info.slug}")
            _print(f"   App permissions: {_names(app_info.permissions)}")

            installations = await auth.client.list_installations(auth.create_jwt())
            _print(f"3. Installations: {len(installations)}")
            for installation in installations:
                account = installation.account.login if installation.account else "?"
                _print(
                    f"   - id {installation.id}, account {account}, "
                    f"repositories: {installation.repository_selection}"
                )
            if not installations:
                _print("   Install the App on a repository, then run this again.")
                return 3

            first = installations[0].id
            # Start from a clean cache so the two calls below are comparable.
            await auth.invalidate_installation(first)
            token = await auth.get_installation_token(first)
            minutes = int(token.remaining(utc_now()).total_seconds() // 60)
            _print(
                f"4. Installation token issued for installation {first}: "
                f"expires in {minutes} minutes. Value: [hidden]"
            )
            again = await auth.get_installation_token(first)
            same = again.token.get_secret_value() == token.token.get_secret_value()
            _print(f"5. Second request served from the Redis cache: {same}")
            return 0 if same else 4
        except GitHubAppError as exc:
            # Our own messages only; they never contain a credential.
            _print(f"Failed: {exc}")
            return 1
    finally:
        await redis.aclose()


def _print_sign_in(settings: Settings) -> None:
    """Facts about "Sign in with GitHub". Nothing is sent anywhere."""
    if settings.github_sign_in_configured:
        _print(
            "Sign in with GitHub: client id, client secret and encryption key are set."
        )
    else:
        _print("Sign in with GitHub: not configured. It needs all of:")
        for name, present in (
            ("GITHUB_APP_CLIENT_ID", settings.github_app_client_id is not None),
            (
                "GITHUB_APP_CLIENT_SECRET",
                settings.github_app_client_secret is not None,
            ),
            # Whether a key is set, and how many. Never the key.
            ("TOKEN_ENCRYPTION_KEYS", bool(settings.encryption_keys())),
        ):
            _print(f"   {name}: {'set' if present else 'MISSING'}")
    if len(settings.encryption_keys()) > 1:
        _print(
            f"   {len(settings.encryption_keys())} encryption keys are configured: "
            "run `uv run poe rotate-encryption-keys`, then remove the old ones."
        )
    _print(f"   Callback URL to register at GitHub: {settings.oauth_callback_url}")
    if not settings.sign_in_allowed_here:
        _print("   Switched off here: sign-in is local-only for now.")


def _names(permissions: dict[str, str]) -> str:
    if not permissions:
        return "none"
    return ", ".join(f"{name}:{level}" for name, level in sorted(permissions.items()))


def main() -> None:
    raise SystemExit(asyncio.run(run()))


if __name__ == "__main__":
    main()
