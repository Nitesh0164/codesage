"""What can go wrong when authenticating as the GitHub App.

These messages are written by us. They never contain a token, a JWT, key
material, a response body or text copied from another exception.
"""


class GitHubAppError(Exception):
    """Base class for every error raised by ``app.github``."""


class GitHubAppKeyError(GitHubAppError):
    """The private key file is missing, misplaced or not a usable RSA key."""


class GitHubAppAuthenticationError(GitHubAppError):
    """GitHub rejected the App JWT (HTTP 401).

    A configuration problem: wrong client id, wrong or revoked private key,
    or a server clock that is off by more than a minute. Retrying won't help.
    """


class InstallationNotFoundError(GitHubAppError):
    """The installation does not exist (HTTP 404), e.g. it was uninstalled."""

    def __init__(self, installation_id: int) -> None:
        self.installation_id = installation_id
        super().__init__(f"GitHub App installation {installation_id} was not found.")


class InstallationAccessDeniedError(GitHubAppError):
    """GitHub refused a token for this installation (HTTP 403 or 422).

    403: the installation is suspended. 422: the requested repositories or
    permissions are not ones this installation was granted.
    """

    def __init__(self, installation_id: int, status_code: int) -> None:
        self.installation_id = installation_id
        self.status_code = status_code
        super().__init__(
            f"GitHub refused a token for installation {installation_id} "
            f"(HTTP {status_code})."
        )


class GitHubUnavailableError(GitHubAppError):
    """GitHub could not answer: timeout, network error, 5xx or rate limit.

    The only error in this module that is worth retrying later.
    """

    def __init__(self, reason: str, retry_after_seconds: int | None = None) -> None:
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"GitHub is unavailable ({reason}).")


class PermissionEndedError(GitHubAppError):
    """Nobody was asked: what allowed this request does not hold any more."""

    def __init__(self) -> None:
        super().__init__("The permission for this request has ended.")


class OAuthExchangeError(GitHubAppError):
    """GitHub refused to turn an authorization code into a user token.

    ``reason`` is one of GitHub's own error names from a fixed list (or
    ``"other"``), never free text from the answer.
    ``configuration_problem`` is True when retrying cannot help because the
    client secret or the callback URL in the settings is wrong.
    """

    def __init__(self, reason: str, *, configuration_problem: bool = False) -> None:
        self.reason = reason
        self.configuration_problem = configuration_problem
        super().__init__(f"GitHub refused the authorization code ({reason}).")


class UserTokenRejectedError(GitHubAppError):
    """GitHub rejected a user access token (HTTP 401): revoked or expired."""

    def __init__(self) -> None:
        super().__init__("GitHub rejected the user access token (HTTP 401).")


class TokenRefreshRefusedError(GitHubAppError):
    """GitHub refused to exchange a refresh token for new tokens.

    ``reason`` is one of GitHub's error names from a fixed list (or
    ``"other"``), never free text. ``token_is_dead`` is True only when
    GitHub said the refresh token itself is wrong, used or expired: then
    the user has to sign in again. A wrong client secret, for example, is
    OUR mistake and must not cost every user their stored tokens.
    """

    def __init__(self, reason: str, *, token_is_dead: bool) -> None:
        self.reason = reason
        self.token_is_dead = token_is_dead
        super().__init__(f"GitHub refused the token refresh ({reason}).")


class UserRequestRefusedError(GitHubAppError):
    """GitHub answered 403 or 404 to a request made as a user.

    The user may not see what was asked for, or it does not exist. Not a
    rate limit (that is ``GitHubUnavailableError``) and not a rejected
    token (``UserTokenRejectedError``).
    """

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"GitHub refused the request (HTTP {status_code}).")


class ListingTooLargeError(GitHubAppError):
    """A listing needs more requests than one sync is allowed to make."""

    def __init__(self) -> None:
        super().__init__("The listing exceeds the request limit of one sync.")
