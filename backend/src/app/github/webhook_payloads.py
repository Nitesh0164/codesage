"""The parts of GitHub's webhook payloads that CodeSage reads.

A payload is checked against these models before anything is stored. Fields
that are not listed are ignored; a listed field with the wrong type makes
the whole payload invalid.

``hide_input_in_errors``: a validation error names the field that was wrong
and never repeats its value, so the error is safe to log.
"""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

_CONFIG = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)

# GitHub ids are positive integers. `strict` refuses "12", 12.0 and True.
# The upper bound is the largest value a BIGINT column can hold.
GitHubId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]

# A pull request's number counts up from 1 within its repository. The upper
# bound is the largest value an INTEGER column can hold.
PullRequestNumber = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]


class AccountData(BaseModel):
    model_config = _CONFIG

    id: GitHubId
    login: Annotated[str, Field(min_length=1, max_length=255)]
    # "User" or "Organization" today; stored as GitHub sends it.
    type: Annotated[str, Field(min_length=1, max_length=32)]


class InstallationData(BaseModel):
    model_config = _CONFIG

    id: GitHubId
    account: AccountData
    repository_selection: Literal["all", "selected"]
    # GitHub sends this as text with a UTC offset, older payloads as a
    # number of seconds. Both are accepted; a time without a zone is not.
    updated_at: AwareDatetime
    suspended_at: AwareDatetime | None = None


class RepositoryData(BaseModel):
    model_config = _CONFIG

    id: GitHubId
    full_name: Annotated[str, Field(min_length=1, max_length=300)]
    private: StrictBool


class VisibilityData(BaseModel):
    """A repository in an event about itself: may everybody read it?"""

    model_config = _CONFIG

    id: GitHubId
    private: StrictBool
    # GitHub's own time of the repository. It puts two of these events in order.
    updated_at: AwareDatetime


class SenderData(BaseModel):
    model_config = _CONFIG

    id: GitHubId


class ReferenceData(BaseModel):
    """An installation or a repository of which only the id is read."""

    model_config = _CONFIG

    id: GitHubId


class PullRequestEvent(BaseModel):
    """`pull_request`: opened, synchronize, reopened, ...

    Which pull request, of which repository, under which installation, and
    nothing else. The title, the author, the branch and the commit are not
    read: whether an event may be reviewed does not depend on them.
    """

    model_config = _CONFIG

    installation: ReferenceData
    repository: ReferenceData
    number: PullRequestNumber


class InstallationEvent(BaseModel):
    """`installation`: created, deleted, suspend, unsuspend, ..."""

    model_config = _CONFIG

    installation: InstallationData
    repositories: tuple[RepositoryData, ...] = ()


class InstallationRepositoriesEvent(BaseModel):
    """`installation_repositories`: added, removed."""

    model_config = _CONFIG

    installation: InstallationData
    repositories_added: tuple[RepositoryData, ...] = ()
    repositories_removed: tuple[RepositoryData, ...] = ()


class RepositoryEvent(BaseModel):
    """`repository`: publicized, privatized, ... The installation is only named."""

    model_config = _CONFIG

    installation: ReferenceData
    repository: VisibilityData


class SenderEvent(BaseModel):
    """Any event, read only for the account that caused it.

    Used next to the event's own model, never instead of it: whether an
    installation event is stored must not depend on its ``sender``.
    """

    model_config = _CONFIG

    sender: SenderData


class AuthorizationEvent(BaseModel):
    """`github_app_authorization`: a user revoked their authorization."""

    model_config = _CONFIG

    sender: SenderData
