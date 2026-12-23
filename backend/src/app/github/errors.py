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
