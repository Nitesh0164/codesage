"""Helpers for the tests of giving and withdrawing consent.

GitHub is never contacted. ``RoutedGitHub`` stands in for the client the
live admin check uses and hands each question to the ``StubGitHub`` of the
user whose token it carries, so "what GitHub says about Alice" is one
dict for her syncs and for her live checks.
"""

from collections.abc import Callable
from datetime import datetime

from pydantic import SecretStr
from sqlalchemy import text

from app.github.user_api import RequestBudget, UserRepository
from app.repositories.context import LiveAdminProof, issue_live_admin_proof
from app.services.admin_check import LiveAdminVerifier
from app.services.sessions import SignedInUser
from support.access import StubGitHub, StubOAuth, token_service
from support.accounts import MovingClock, SessionFactory

# The body an administrator's browser sends with "I agree".
ACCEPT_V1 = {"consent_text_version": "v1", "accepted": True}


class RoutedGitHub:
    """Stands in for ``GitHubUserClient`` in the live admin check.

    ``owner_of`` says whose stand-in answers a token. A token nobody owns
    is a test that forgot something, not a 401: it raises.
    """

    def __init__(self, owner_of: Callable[[str], StubGitHub | None]) -> None:
        self._owner_of = owner_of
        self.questions = 0

    async def find_installation_repository(
        self,
        access_token: SecretStr,
        installation_id: int,
        repository_id: int,
        budget: RequestBudget,
    ) -> UserRepository | None:
        self.questions += 1
        stub = self._owner_of(access_token.get_secret_value())
        if stub is None:
            raise AssertionError("a token no stand-in user owns")
        return await stub.find_installation_repository(
            access_token, installation_id, repository_id, budget
        )


def verifier(
    factory: SessionFactory,
    github: RoutedGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
    *,
    max_requests: int = 10,
) -> LiveAdminVerifier:
    return LiveAdminVerifier(
        factory,
        token_service(factory, oauth, clock),
        github,  # type: ignore[arg-type]
        max_requests=max_requests,
        clock=clock,
    )


async def put_text_into_force(factory: SessionFactory, version: str) -> None:
    """What ``uv run poe consent-text-activate`` writes."""
    async with factory() as session, session.begin():
        await session.execute(
            text("INSERT INTO consent_text_activations (version_number) VALUES (:n)"),
            {"n": int(version[1:])},
        )


async def proof_for(
    factory: SessionFactory,
    user: SignedInUser,
    repository_id: int,
    asked_at: datetime,
) -> LiveAdminProof:
    """A real proof, as if GitHub had just said "admin" about this user
    and this repository, in the installation the database shows.

    For the tests of the data layer, which start where the live check
    ends. Built by the real issuer; the ids are read from the database.
    """
    async with factory() as session:
        found = await session.execute(
            text(
                "SELECT r.github_repository_id, i.github_installation_id "
                "FROM repositories r "
                "JOIN installations i ON i.id = r.installation_id "
                "WHERE r.id = :repository"
            ),
            {"repository": repository_id},
        )
        row = found.one()
    proof = issue_live_admin_proof(
        user_id=user.user_id,
        github_repository_id=row.github_repository_id,
        github_installation_id=row.github_installation_id,
        answered="admin",
        asked_at=asked_at,
    )
    assert proof is not None
    return proof
