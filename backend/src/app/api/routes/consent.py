"""Consent to AI reviews, over HTTP.

    GET    /api/v1/consent-text               what an administrator is asked
                                              to accept
    GET    /api/v1/repos/{repo_id}/consent    whether the repository has
                                              consent (anybody who may see it)
    POST   /api/v1/repos/{repo_id}/consent    give it
    DELETE /api/v1/repos/{repo_id}/consent    withdraw it
    PUT    /api/v1/repos/{repo_id}/reviews    switch the reviews on or off

Reviews are off for every repository until somebody who administers it
accepts the text AND switches them on. The dashboard shows the text
exactly as it comes from here and sends its ``version`` back with the
consent, so the record says which text was accepted.

Switching on needs a consent for the current text (409
``consent_required`` without one) and, like giving consent, GitHub's
confirmation. Switching off needs neither. Whenever a consent ends, the
reviews go off with it and stay off until somebody switches them on again.

Giving and withdrawing need two things: the stored permission ``admin``,
and GitHub confirming it at that moment, asked with the user's own token
(``app.services.consents``). Who may not do it gets 404, the same answer a
repository that does not exist gives.

All changing requests pass the CSRF check before anything else: it is
part of finding out who the user is (``app.api.deps.get_optional_user``).

The text is the same for every signed-in user: it depends on the settings
of this installation of CodeSage, not on who asks. It still needs a
session, like everything else under ``/api/v1`` that is not a health
check.

``Cache-Control: no-store``: the answers are personal and change.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool

from app.api.deps import (
    get_consent_service,
    get_current_user,
    get_repository_consent_service,
    get_request_record,
)
from app.api.rate_limits import limit_user
from app.api.routes.repos import RepoId
from app.services.consents import (
    ConsentService,
    ConsentState,
    RepositoryConsentService,
    RequestRecord,
)
from app.services.sessions import SignedInUser

router = APIRouter(tags=["consent"], dependencies=[Depends(limit_user)])


class ConsentTextResponse(BaseModel):
    # "v1", "v2", ...: consent is given for exactly this version.
    version: str
    title: str
    # Plain text. Paragraphs are separated by an empty line; a line that
    # starts with "- " is a list item.
    body: str


def _only_true(value: object) -> object:
    """``true`` and nothing that merely equals it.

    In Python ``1 == True`` (and ``1.0 == True``), and that is how a
    ``Literal[True]`` compares: without this check a body with
    ``"accepted": 1`` would count as a yes.
    """
    if value is not True:
        raise ValueError("must be true")
    return value


class ConsentRequest(BaseModel):
    """What the browser sends when the administrator presses "I agree".

    Strict and closed: a string is a string, ``true`` is ``true`` (not 1,
    not "yes"), and a field that is not listed here refuses the request.
    Nothing in the body says who consents or for which repository; that
    comes from the session and the address.
    """

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    # The ``version`` of the text that was on the screen.
    consent_text_version: Annotated[str, Field(min_length=1, max_length=8)]
    # Consent is an explicit yes. There is no way to send a no.
    accepted: Annotated[Literal[True], BeforeValidator(_only_true)]


class ReviewsRequest(BaseModel):
    """The switch, as the browser sends it. ``true`` or ``false`` and
    nothing that merely looks like one of them (not 1, not "on")."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    enabled: StrictBool


class ConsentStateResponse(BaseModel):
    repository_id: int
    # true = reviews may run for this repository (once they are switched
    # on): a consent exists that counts today, for the current text.
    active: bool
    current_text_version: str
    granted_at: datetime | None
    granted_by_you: bool
    # true = pull requests of this repository are reviewed: an
    # administrator switched the reviews on AND ``active`` is true.
    reviews_enabled: bool
    # Whether the user's stored permission is admin. GitHub is asked again
    # when they actually give or withdraw.
    can_change: bool


def _state(state: ConsentState) -> ConsentStateResponse:
    # Built field by field: nothing reaches the answer by accident.
    return ConsentStateResponse(
        repository_id=state.repository_id,
        active=state.active,
        current_text_version=state.current_text_version,
        granted_at=state.granted_at,
        granted_by_you=state.granted_by_you,
        reviews_enabled=state.reviews_enabled,
        can_change=state.can_change,
    )


@router.get("/consent-text", response_model=ConsentTextResponse)
async def consent_text(
    _user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[ConsentService, Depends(get_consent_service)],
) -> ConsentTextResponse:
    text = service.current_text()
    return ConsentTextResponse(version=text.version, title=text.title, body=text.body)


@router.get("/repos/{repo_id}/consent", response_model=ConsentStateResponse)
async def repository_consent(
    repo_id: RepoId,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[
        RepositoryConsentService, Depends(get_repository_consent_service)
    ],
) -> ConsentStateResponse:
    response.headers["Cache-Control"] = "no-store"
    return _state(await service.state_for(user, repo_id))


@router.post("/repos/{repo_id}/consent", response_model=ConsentStateResponse)
async def give_repository_consent(
    repo_id: RepoId,
    body: ConsentRequest,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[
        RepositoryConsentService, Depends(get_repository_consent_service)
    ],
) -> ConsentStateResponse:
    response.headers["Cache-Control"] = "no-store"
    state = await service.give(
        user, repo_id, accepted_version=body.consent_text_version
    )
    return _state(state)


@router.delete("/repos/{repo_id}/consent", response_model=ConsentStateResponse)
async def withdraw_repository_consent(
    repo_id: RepoId,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[
        RepositoryConsentService, Depends(get_repository_consent_service)
    ],
    record: Annotated[RequestRecord, Depends(get_request_record)],
) -> ConsentStateResponse:
    response.headers["Cache-Control"] = "no-store"
    return _state(await service.withdraw(user, repo_id, request=record))


@router.put("/repos/{repo_id}/reviews", response_model=ConsentStateResponse)
async def switch_repository_reviews(
    repo_id: RepoId,
    body: ReviewsRequest,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[
        RepositoryConsentService, Depends(get_repository_consent_service)
    ],
) -> ConsentStateResponse:
    response.headers["Cache-Control"] = "no-store"
    if body.enabled:
        return _state(await service.enable_reviews(user, repo_id))
    return _state(await service.disable_reviews(user, repo_id))
