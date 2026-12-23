"""The App JWT: how CodeSage proves to GitHub that it is the App.

A JWT (JSON Web Token) is three base64 parts joined by dots:

    header    {"alg": "RS256", "typ": "JWT"}
    payload   {"iss": <client id>, "iat": <issued at>, "exp": <expires at>}
    signature RSA signature of "header.payload", made with the private key

GitHub holds the matching PUBLIC key. If the signature verifies, the request
comes from the holder of the private key. The JWT is only good for asking
GitHub for an installation token (and for a few App-level endpoints); it
cannot read a repository.

It is created fresh for every use and never stored: signing takes about a
millisecond, and a stored JWT would be one more credential to protect.
"""

from datetime import datetime, timedelta

from app.github.app_key import AppPrivateKey

# GitHub rejects a JWT that expires more than 10 minutes in the future.
# 9 minutes leaves room for a clock that runs a little fast.
JWT_LIFETIME = timedelta(minutes=9)

# "Issued 60 seconds ago": if our clock is slightly ahead of GitHub's, a JWT
# issued "now" would look like it comes from the future and be rejected.
JWT_CLOCK_DRIFT = timedelta(seconds=60)


def create_app_jwt(key: AppPrivateKey, client_id: str, now: datetime) -> str:
    """Sign a short-lived JWT that identifies the App.

    ``now`` is passed in (instead of read from the clock here) so tests can
    use a fixed time.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    claims = {
        # Issuer: which App is speaking.
        "iss": client_id,
        "iat": int((now - JWT_CLOCK_DRIFT).timestamp()),
        "exp": int((now + JWT_LIFETIME).timestamp()),
    }
    return key.sign_jwt(claims)
