"""Access changes. After every change everybody is asked everything again.

Each test lets something happen (a role is lowered, an installation is
suspended, a repository moves, access gets too old, ...). The event is
applied twice: to the database, through the real handlers and the real
sync, and to the model. ``world.problems()`` then asks every address as
every actor and compares.

The last test does the same with random sequences of events. The sequences
come from fixed seeds: the same events in the same order on every run.
"""

from dataclasses import replace

import pytest
from limits import RateLimitItemPerMinute
from sqlalchemy import text

from app.api import rate_limits
from app.services.access_sync import AccessSyncOutcome
from support.access import MAX_AGE
from support.isolation import (
    PEOPLE,
    REPOS,
    REPOS_PATH,
    REVIEWS_PER_ACCOUNT,
    TENANTS,
    WALK_SEEDS,
    WALK_STEPS,
    World,
    apply,
    choose,
    describe,
    planned_walk,
    walk_generator,
)


@pytest.fixture(autouse=True)
def _no_rate_limit_in_the_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests ask for everything as everybody, again after each event. Too
    many requests (429) is no answer to the question they ask. The limits have
    their own tests (test_rate_limits.py)."""
    for name in ("READ", "WRITE", "ANONYMOUS"):
        limit = getattr(rate_limits, name)
        monkeypatch.setattr(
            rate_limits, name, replace(limit, rate=RateLimitItemPerMinute(1_000_000))
        )


async def _roles(world: World, actor: str) -> dict[str, str]:
    """What the API shows this actor: repository -> role."""
    listed = (await world.call(actor, "GET", REPOS_PATH, params={"limit": 100})).json()
    names = {world.repo_ids[key]: key for key in REPOS}
    return {names[item["id"]]: item["permission"] for item in listed["repositories"]}


async def _status(world: World, actor: str, repo: str) -> int:
    return (await world.call(actor, "GET", world.repo_path(repo))).status_code


# --- GitHub changes its mind ------------------------------------------------------


async def test_a_lowered_role_is_lowered_for_that_user_alone(world: World) -> None:
    world.say("alice", "acme", "A1", "read")
    await world.sync("alice")

    assert await _roles(world, "alice") == {"A1": "read", "A2": "write", "S": "admin"}
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []


async def test_a_user_dropped_from_a_shared_repository_loses_only_that(
    world: World,
) -> None:
    world.say("bob", "acme", "S", None)
    await world.sync("bob")

    assert await _status(world, "bob", "S") == 404
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read"}
    assert (await _roles(world, "alice"))["S"] == "admin"
    assert await world.problems() == []


async def test_what_github_says_reaches_nobody_without_a_sync(world: World) -> None:
    # GitHub would now call bob an admin of everything. Nobody asked it.
    for repo in ("A1", "A2", "S"):
        world.say("bob", "acme", repo, "admin")

    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []


async def test_a_new_collaborator_sees_the_repository_after_their_own_sync(
    world: World,
) -> None:
    world.say("carol", "globex", "B2", "triage")
    # Somebody else's sync does not bring carol's access.
    await world.sync("bob")
    assert await _roles(world, "carol") == {}

    await world.sync("carol")

    assert await _roles(world, "carol") == {"B2": "triage"}
    assert await _status(world, "carol", "B1") == 404
    assert await world.problems() == []


@pytest.mark.parametrize(
    ("tenant", "repo", "why"),
    [
        ("globex", "A1", "listed under an installation it does not belong to"),
        ("acme", "B1", "listed under an installation it does not belong to"),
    ],
)
async def test_a_listing_that_names_the_wrong_installation_grants_nothing(
    world: World, tenant: str, repo: str, why: str
) -> None:
    # carol's GitHub answer claims a repository under the other installation.
    world.say("carol", tenant, repo, "admin")
    await world.sync("carol")

    assert await _roles(world, "carol") == {}, why
    assert await world.problems() == []
    # Not even a row that the reading side would have to refuse.
    assert await world.stored_problems() == []
    assert world.user_ids["carol"] not in {
        row[0] for row in (await world.snapshot("repo_access"))["repo_access"]
    }


async def test_one_users_sync_writes_no_row_for_anybody_else(world: World) -> None:
    before = await world.snapshot("repo_access")
    world.say("carol", "acme", "A2", "maintain")

    await world.sync("carol")

    after = await world.snapshot("repo_access")
    carol = world.user_ids["carol"]
    others_before = [row for row in before["repo_access"] if row[0] != carol]
    others_after = [row for row in after["repo_access"] if row[0] != carol]
    assert others_after == others_before
    assert len(after["repo_access"]) == len(before["repo_access"]) + 1


# --- Installations ------------------------------------------------------------------


async def test_a_suspended_installation_gives_nobody_anything(world: World) -> None:
    await world.suspend("acme")

    assert await _roles(world, "alice") == {}
    # bob loses the shared repository and keeps his own installation's.
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read"}
    assert await world.problems() == []


async def test_ending_a_suspension_gives_nothing_back_by_itself(world: World) -> None:
    await world.suspend("acme")
    await world.unsuspend("acme")

    assert await _roles(world, "alice") == {}
    assert await world.problems() == []

    # Each user gets back what GitHub confirms for THEM, when THEY sync.
    await world.sync("alice")

    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert "S" not in await _roles(world, "bob")
    assert await world.problems() == []


async def test_a_sync_during_a_suspension_grants_nothing_there(world: World) -> None:
    await world.suspend("acme")

    await world.sync("alice")
    await world.sync("bob")

    assert await _roles(world, "alice") == {}
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read"}
    assert await world.problems() == []
    # The syncs wrote no row under the suspended installation.
    assert await world.stored_problems() == []


async def test_a_sync_grants_nothing_under_a_suspension_github_did_not_mention(
    world: World,
) -> None:
    """GitHub's answer is from before the suspension: it lists the
    installation and its repositories as usual. CodeSage was told about
    the suspension by a webhook, and its own record decides."""
    await world.suspend("acme")

    await world.sync("alice", github_knows_suspensions=False)
    await world.sync("bob", github_knows_suspensions=False)

    assert await _roles(world, "alice") == {}
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read"}
    assert await world.problems() == []
    # Not even rows that would count the moment the suspension ends.
    assert await world.stored_problems() == []

    await world.unsuspend("acme")

    assert await _roles(world, "alice") == {}
    assert await world.problems() == []


@pytest.mark.parametrize("event", ["suspend", "uninstall"])
async def test_an_installation_that_ends_while_a_sync_is_running(
    world: World, event: str
) -> None:
    """The sync has GitHub's answer in its hands (acme: three repositories
    for alice) and has already checked that acme is active. Before it
    writes, the webhook arrives: acme is suspended, or uninstalled. The
    write step checks again, under a lock, and writes nothing for acme."""

    async def the_webhook_arrives() -> None:
        await (world.suspend("acme") if event == "suspend" else world.uninstall("acme"))

    world.meanwhile("alice", the_webhook_arrives)
    await world.sync("alice", github_knows_suspensions=False)

    # The event really happened inside the sync.
    assert world.stubs["alice"].meanwhile is None
    assert not world.model.active("acme")
    assert await _roles(world, "alice") == {}
    assert await world.stored_problems() == []
    assert await world.problems() == []

    # bob's sync at the same moment keeps what is his, and nothing of acme.
    await world.sync("bob", github_knows_suspensions=False)
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read"}
    assert await world.stored_problems() == []


async def test_an_uninstall_is_final_for_everybody(world: World) -> None:
    await world.uninstall("globex")

    assert await _roles(world, "bob") == {"S": "read"}
    assert await world.problems() == []

    # Nothing brings it back: not a sync, not a late event.
    await world.sync("bob")
    await world.unsuspend("globex")
    await world.add("B1", "globex")
    await world.sync("bob")

    assert await _roles(world, "bob") == {"S": "read"}
    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert await world.problems() == []


# --- Repositories ---------------------------------------------------------------------


async def test_a_removed_repository_is_gone_for_everybody_at_once(world: World) -> None:
    await world.remove("S", "acme")

    assert await _status(world, "alice", "S") == 404
    assert await _status(world, "bob", "S") == 404
    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write"}
    assert await world.problems() == []


async def test_a_repository_that_comes_back_needs_each_users_sync(world: World) -> None:
    await world.remove("S", "acme")
    await world.add("S", "acme")

    assert await _status(world, "alice", "S") == 404
    assert await world.problems() == []

    await world.sync("bob")

    assert await _status(world, "bob", "S") == 200
    assert await _status(world, "alice", "S") == 404
    assert await world.problems() == []


async def test_another_installation_cannot_remove_my_repository(world: World) -> None:
    # GLOBEX reports "A1 removed". A1 was never theirs.
    await world.remove("A1", "globex")

    assert await _status(world, "alice", "A1") == 200
    assert await world.problems() == []


async def test_a_moved_repository_takes_no_old_access_along(world: World) -> None:
    await world.move("A1", "globex")

    # alice's row was for A1 under ACME. It does not follow the repository.
    assert await _status(world, "alice", "A1") == 404
    # And nobody at GLOBEX sees it just because it arrived there.
    assert await _status(world, "bob", "A1") == 404
    assert await world.problems() == []

    # alice syncs: GitHub still lists A1 for her under ACME, where CodeSage
    # no longer has it. That grants nothing.
    await world.sync("alice")
    assert await _status(world, "alice", "A1") == 404

    world.say("bob", "globex", "A1", "maintain")
    await world.sync("bob")

    assert (await _roles(world, "bob"))["A1"] == "maintain"
    assert await _status(world, "alice", "A1") == 404
    shown = (await world.call("bob", "GET", world.repo_path("A1"))).json()
    # The repository under its new account's name.
    globex, atlas = TENANTS["globex"].account_login, REPOS["A1"].name
    assert shown["full_name"] == f"{globex}/{atlas}"
    assert (globex[:6], atlas[:5]) == ("globex", "atlas")
    assert await world.problems() == []


async def test_a_move_whose_events_arrive_in_the_wrong_order(world: World) -> None:
    # "Added at GLOBEX" arrives first, "removed at ACME" late.
    await world.add("A1", "globex")

    assert await _status(world, "alice", "A1") == 404
    assert await world.problems() == []

    await world.remove("A1", "acme")

    # The late removal is not ACME's to make any more: A1 stays at GLOBEX.
    world.say("bob", "globex", "A1", "write")
    await world.sync("bob")
    assert (await _roles(world, "bob"))["A1"] == "write"
    assert await world.problems() == []


# --- Time ---------------------------------------------------------------------------


async def test_access_that_gets_too_old_is_worth_nothing_for_that_user(
    world: World,
) -> None:
    world.wait(30)
    await world.sync("bob")
    world.wait(MAX_AGE.total_seconds() / 60 - 30)

    listed = (await world.call("alice", "GET", REPOS_PATH)).json()
    assert listed["repositories"] == []
    assert listed["access_is_fresh"] is False
    assert await _status(world, "alice", "A1") == 404
    # bob's own sync is younger: nothing changes for him.
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []

    await world.sync("alice")

    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert await world.problems() == []


async def test_one_users_fresh_sync_does_not_refresh_anybody_else(world: World) -> None:
    world.wait(MAX_AGE.total_seconds() / 60 + 1)
    await world.sync("bob")

    # alice shares a repository with bob. His sync is not hers.
    assert await _roles(world, "alice") == {}
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []


# --- Leaving ------------------------------------------------------------------------


async def test_a_revocation_ends_one_persons_access_and_nobody_elses(
    world: World,
) -> None:
    await world.revoke("alice")

    assert (await world.call("alice", "GET", REPOS_PATH)).status_code == 401
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []


async def test_signing_in_again_after_a_revocation_starts_with_nothing(
    world: World,
) -> None:
    await world.revoke("alice")
    await world.sign_in("alice")

    listed = (await world.call("alice", "GET", REPOS_PATH)).json()
    assert listed["repositories"] == []
    assert listed["access_is_fresh"] is False
    assert await world.problems() == []

    await world.sync("alice")

    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert await world.problems() == []


async def test_a_sync_without_stored_tokens_grants_nothing(world: World) -> None:
    await world.revoke("bob")
    world.say("bob", "acme", "A1", "admin")

    outcome = await world.try_sync("bob")

    assert outcome is not AccessSyncOutcome.SYNCED
    assert await world.snapshot("repo_access") == {
        "repo_access": [
            row
            for row in (await world.snapshot("repo_access"))["repo_access"]
            if row[0] != world.user_ids["bob"]
        ]
    }
    assert await world.problems() == []


# --- A row that should not be there ---------------------------------------------------
#
# Everything above takes access away by DELETING rows. These tests assume
# that the deletion did not happen, or that a late job wrote a row back:
# the row is put into the table by hand. The reading side has to refuse it
# on its own. (That a matching row does open the repository is shown in
# test_isolation_matrix.py: the check notices a smuggled row.)


async def _leave_row(
    world: World,
    person: str,
    repo: str,
    *,
    under: str | None = None,
    seconds_older: int = 0,
) -> None:
    """Write an admin row for this person straight into ``repo_access``.

    ``under``: the installation the row names (default: the one the
    repository belongs to). ``seconds_older``: how much older than the
    person's latest sync the row claims to be.
    """
    async with world.factory() as session, session.begin():
        written = await session.execute(
            text(
                "INSERT INTO repo_access "
                "(user_id, repository_id, installation_id, permission, synced_at) "
                "SELECT u.id, r.id, COALESCE(:under, r.installation_id), 'admin', "
                "u.access_synced_at - make_interval(secs => :older) "
                "FROM users u, repositories r WHERE u.id = :user AND r.id = :repo "
                "ON CONFLICT (user_id, repository_id) DO UPDATE SET "
                "installation_id = EXCLUDED.installation_id, "
                "permission = EXCLUDED.permission, synced_at = EXCLUDED.synced_at "
                "RETURNING user_id"
            ),
            {
                "user": world.user_ids[person],
                "repo": world.repo_ids[repo],
                "under": None if under is None else world.installation_ids[under],
                "older": seconds_older,
            },
        )
        # The row really is there: the test does not pass for lack of it.
        assert written.all() == [(world.user_ids[person],)]


async def test_a_row_left_from_an_earlier_sync_opens_nothing(world: World) -> None:
    # As if a sync that started before alice's latest one finished after it
    # and still wrote what it had been told: admin of bob's repository.
    await _leave_row(world, "alice", "B1", seconds_older=1)

    assert await _status(world, "alice", "B1") == 404
    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert await world.problems() == []


async def test_a_row_left_for_a_removed_repository_opens_nothing(world: World) -> None:
    await world.remove("A2", "acme")
    await _leave_row(world, "alice", "A2")
    await _leave_row(world, "bob", "A2")

    assert await _status(world, "alice", "A2") == 404
    assert await _status(world, "bob", "A2") == 404
    assert "A2" not in await _roles(world, "alice")
    assert await world.problems() == []


async def test_a_row_left_under_a_suspended_installation_opens_nothing(
    world: World,
) -> None:
    await world.suspend("globex")
    await _leave_row(world, "bob", "B1")
    await _leave_row(world, "alice", "B2")

    assert await _status(world, "bob", "B1") == 404
    assert await _status(world, "alice", "B2") == 404
    # What bob has elsewhere is not touched by it.
    assert await _roles(world, "bob") == {"S": "read"}
    assert await world.problems() == []


async def test_a_row_left_under_an_uninstalled_installation_opens_nothing(
    world: World,
) -> None:
    await world.uninstall("globex")
    await _leave_row(world, "bob", "B1")
    await _leave_row(world, "alice", "B2")

    assert await _status(world, "bob", "B1") == 404
    assert await _status(world, "alice", "B2") == 404
    assert await _roles(world, "bob") == {"S": "read"}
    assert await world.problems() == []


async def test_an_uninstalled_installation_opens_nothing_whatever_else_is_stored(
    world: World,
) -> None:
    """An uninstall also marks every repository of the installation as
    removed, so the test above cannot tell which of the two conditions
    refused. Here the repository is NOT marked: the uninstall alone has to
    be enough."""
    await world.uninstall("globex")
    async with world.factory() as session, session.begin():
        unmarked = await session.execute(
            text(
                "UPDATE repositories SET removed_at = NULL "
                "WHERE id = :repo AND removed_at IS NOT NULL RETURNING id"
            ),
            {"repo": world.repo_ids["B1"]},
        )
        assert unmarked.all() == [(world.repo_ids["B1"],)]
    await _leave_row(world, "bob", "B1")
    await _leave_row(world, "alice", "B1")

    for actor in ("bob", "alice"):
        answer = await world.call(actor, "GET", world.repo_path("B1"))
        listed = await world.call(actor, "GET", REPOS_PATH)

        assert answer.status_code == 404
        assert world.leaks(actor, answer) == []
        assert world.leaks(actor, listed) == []
    assert await _roles(world, "bob") == {"S": "read"}
    assert await _roles(world, "alice") == {"A1": "admin", "A2": "write", "S": "admin"}


async def test_a_row_that_names_another_installation_opens_nothing(
    world: World,
) -> None:
    # bob's row for alice's A1, filed under bob's own (active) installation.
    await _leave_row(world, "bob", "A1", under="globex")

    assert await _status(world, "bob", "A1") == 404
    assert await _roles(world, "bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert await world.problems() == []


# --- Consent, through all of the above ------------------------------------------------


async def _all_is_as_the_model_says(world: World) -> None:
    """Everybody asks everything (also every repository's consent and its
    runs), and the tables hold exactly the model's access rows, open
    consents and runs."""
    assert await world.problems() == []
    assert await world.stored_problems() == []
    assert await world.run_problems() == []


async def test_a_consent_ends_with_what_it_was_given_for_and_never_returns(
    world: World,
) -> None:
    for giver, repo in (("alice", "A1"), ("alice", "S"), ("bob", "B1")):
        assert await world.give(giver, repo) == 200
    await _all_is_as_the_model_says(world)

    # A repository leaves the installation and comes back.
    await world.remove("A1", "acme")
    assert set(world.model.consents) == {"S", "B1"}
    await _all_is_as_the_model_says(world)
    await world.add("A1", "acme")
    await world.sync("alice")
    assert world.model.visible("alice")["A1"] == "admin"
    assert set(world.model.consents) == {"S", "B1"}
    await _all_is_as_the_model_says(world)
    # Its administrator can agree again: a new decision.
    assert await world.give("alice", "A1") == 200
    await _all_is_as_the_model_says(world)

    # A suspension, and its end.
    await world.suspend("acme")
    assert set(world.model.consents) == {"B1"}
    assert await world.give("alice", "A1") == 404
    await _all_is_as_the_model_says(world)
    await world.unsuspend("acme")
    await world.sync("alice")
    await world.sync("bob")
    assert world.model.visible("alice")["A1"] == "admin"
    assert set(world.model.consents) == {"B1"}
    await _all_is_as_the_model_says(world)

    # A repository moves to the other installation.
    await world.move("B1", "acme")
    assert world.model.consents == {}
    await world.sync("bob")
    await _all_is_as_the_model_says(world)


async def test_a_consent_outlives_its_givers_access_and_stays_visible_to_readers(
    world: World,
) -> None:
    assert await world.give("alice", "S") == 200

    # alice takes the App's authorization away at GitHub.
    await world.revoke("alice")

    # The repository's consent stands (it is the repository's, not hers).
    # bob, who reads S, still sees it; alice sees nothing any more.
    assert set(world.model.consents) == {"S"}
    assert world.model.visible("alice") == {}
    state = await world.call("bob", "GET", world.consent_path("S"))
    assert (state.status_code, state.json()["active"]) == (200, True)
    assert state.json()["granted_by_you"] is False
    await _all_is_as_the_model_says(world)

    # She signs in again: nothing until her sync, then she may withdraw.
    await world.sign_in("alice")
    assert await world.withdraw("alice", "S") == 404
    await world.sync("alice")
    assert await world.withdraw("alice", "S") == 200
    assert world.model.consents == {}
    await _all_is_as_the_model_says(world)


async def test_access_that_got_too_old_changes_no_consent(world: World) -> None:
    assert await world.give("alice", "A1") == 200
    world.wait(46)

    # GitHub would still say "admin". The stored permission is too old to
    # count, so nobody asks.
    assert world.live_github is not None
    asked = list(world.live_github.questions)
    assert await world.withdraw("alice", "A1") == 404
    assert await world.give("alice", "S") == 404
    assert world.live_github.questions == asked

    assert set(world.model.consents) == {"A1"}
    await _all_is_as_the_model_says(world)
    await world.sync("alice")
    assert await world.withdraw("alice", "A1") == 200
    await _all_is_as_the_model_says(world)


async def test_an_uninstall_ends_every_consent_of_that_installation_only(
    world: World,
) -> None:
    for giver, repo in (("alice", "A1"), ("alice", "S"), ("bob", "B1")):
        assert await world.give(giver, repo) == 200

    await world.uninstall("acme")

    assert set(world.model.consents) == {"B1"}
    await _all_is_as_the_model_says(world)
    assert await world.give("alice", "A1") == 404
    await _all_is_as_the_model_says(world)


# --- The reviews switch, through all of the above -------------------------------------


async def _reviewed(world: World) -> None:
    """alice and bob consent for what they administer and switch its
    reviews on."""
    for giver, repo in (("alice", "A1"), ("alice", "S"), ("bob", "B1")):
        assert await world.give(giver, repo) == 200
        assert await world.enable(giver, repo) == 200
    assert world.model.reviews == {"A1", "S", "B1"}
    await _all_is_as_the_model_says(world)


async def test_reviews_end_with_the_consent_and_never_return_by_themselves(
    world: World,
) -> None:
    await _reviewed(world)

    # The administrator withdraws, and agrees again a moment later.
    assert await world.withdraw("alice", "S") == 200
    assert world.model.reviews == {"A1", "B1"}
    await _all_is_as_the_model_says(world)
    assert await world.give("alice", "S") == 200
    assert world.model.reviews == {"A1", "B1"}
    await _all_is_as_the_model_says(world)

    # A repository leaves the installation and comes back.
    await world.remove("A1", "acme")
    assert world.model.reviews == {"B1"}
    await _all_is_as_the_model_says(world)
    await world.add("A1", "acme")
    await world.sync("alice")
    # No consent: the switch cannot be moved. With one: still off, until
    # somebody says "on".
    assert await world.enable("alice", "A1") == 409
    assert await world.give("alice", "A1") == 200
    assert world.model.reviews == {"B1"}
    await _all_is_as_the_model_says(world)
    assert await world.enable("alice", "A1") == 200
    assert await world.enable("alice", "S") == 200
    assert world.model.reviews == {"A1", "S", "B1"}
    await _all_is_as_the_model_says(world)

    # A suspension, and its end.
    await world.suspend("acme")
    assert world.model.reviews == {"B1"}
    assert await world.enable("alice", "A1") == 404
    assert await world.disable("alice", "A1") == 404
    await _all_is_as_the_model_says(world)
    await world.unsuspend("acme")
    await world.sync("alice")
    await world.sync("bob")
    assert world.model.visible("alice")["A1"] == "admin"
    assert world.model.reviews == {"B1"}
    assert await world.enable("alice", "A1") == 409
    await _all_is_as_the_model_says(world)

    # A repository moves to the other installation.
    await world.move("B1", "acme")
    assert world.model.reviews == set()
    await world.sync("bob")
    await _all_is_as_the_model_says(world)


async def test_an_uninstall_ends_the_reviews_of_that_installation_only(
    world: World,
) -> None:
    await _reviewed(world)

    await world.uninstall("acme")

    assert world.model.reviews == {"B1"}
    await _all_is_as_the_model_says(world)
    assert await world.enable("alice", "A1") == 404
    await _all_is_as_the_model_says(world)


async def test_the_switch_outlives_its_administrators_access(world: World) -> None:
    await _reviewed(world)

    # alice takes the App's authorization away at GitHub. The repository
    # keeps its consent and its switch; she cannot move either any more.
    await world.revoke("alice")

    assert world.model.reviews == {"A1", "S", "B1"}
    state = await world.call("bob", "GET", world.consent_path("S"))
    assert (state.status_code, state.json()["reviews_enabled"]) == (200, True)
    await _all_is_as_the_model_says(world)

    await world.sign_in("alice")
    assert await world.disable("alice", "S") == 404
    await world.sync("alice")
    assert await world.disable("alice", "S") == 200
    assert world.model.reviews == {"A1", "B1"}
    await _all_is_as_the_model_says(world)


async def test_access_that_got_too_old_moves_no_switch(world: World) -> None:
    await _reviewed(world)
    world.wait(46)

    assert world.live_github is not None
    asked = list(world.live_github.questions)
    assert await world.disable("alice", "A1") == 404
    assert await world.enable("bob", "B1") == 404
    assert world.live_github.questions == asked

    assert world.model.reviews == {"A1", "S", "B1"}
    await _all_is_as_the_model_says(world)
    await world.sync("alice")
    assert await world.disable("alice", "A1") == 200
    await _all_is_as_the_model_says(world)


# --- The runs of pull request events, through all of the above ------------------------


async def test_the_runs_of_a_repository_are_shown_to_those_who_see_it(
    world: World,
) -> None:
    await world.pull_requests_everywhere()
    await _all_is_as_the_model_says(world)

    # Five repositories, five runs: an event from an installation that does
    # not have the repository left none.
    assert len(world.model.runs) == len(REPOS)
    # Any role will do, and carol and dana (an administrator of CodeSage)
    # see no repository and so no runs.
    assert await world.shown_runs("alice", "S") == await world.shown_runs("bob", "S")
    assert len(await world.shown_runs("bob", "B2") or []) == 1
    for repo in REPOS:
        assert await world.shown_runs("carol", repo) is None
        assert await world.shown_runs("dana", repo) is None
    assert await world.shown_runs("bob", "A1") is None
    assert await world.shown_runs("alice", "B1") is None


async def test_each_result_of_an_event_follows_the_consent_and_the_switch(
    world: World,
) -> None:
    assert await world.pull_request("A1", "acme") == "skipped_no_consent"
    assert await world.give("alice", "A1") == 200
    assert await world.pull_request("A1", "acme") == "skipped_reviews_off"
    assert await world.enable("alice", "A1") == 200
    assert await world.pull_request("A1", "acme") == "queued"
    # One repository's consent is no other's.
    assert await world.pull_request("S", "acme") == "skipped_no_consent"
    assert await world.withdraw("alice", "A1") == 200
    assert await world.pull_request("A1", "acme") == "skipped_no_consent"

    assert [(run.repo, run.status) for run in world.model.runs] == [
        ("A1", "skipped_no_consent"),
        ("A1", "skipped_reviews_off"),
        ("A1", "queued"),
        ("S", "skipped_no_consent"),
        ("A1", "skipped_no_consent"),
    ]
    await _all_is_as_the_model_says(world)


async def test_a_moved_repository_takes_none_of_its_runs_along(world: World) -> None:
    await world.pull_request("A1", "acme")
    await world.move("A1", "globex")
    world.say("bob", "globex", "A1", "admin")
    await world.sync("bob")

    # bob administers it now, and it has no history for him.
    assert world.model.visible("bob")["A1"] == "admin"
    assert await world.shown_runs("bob", "A1") == []
    assert await world.shown_runs("alice", "A1") is None
    await _all_is_as_the_model_says(world)

    # A late event of the former owner, and one of the new one.
    await world.pull_request("A1", "acme")
    assert await world.shown_runs("bob", "A1") == []
    await world.pull_request("A1", "globex")
    assert len(await world.shown_runs("bob", "A1") or []) == 1
    await _all_is_as_the_model_says(world)

    # And back: each side has its own time with the repository, only.
    await world.move("A1", "acme")
    await world.sync("alice")
    await world.pull_request("A1", "acme")
    assert len(world.model.runs) == 3
    assert len(await world.shown_runs("alice", "A1") or []) == 2
    assert await world.shown_runs("bob", "A1") is None
    await _all_is_as_the_model_says(world)


async def test_the_runs_are_out_of_sight_as_long_as_the_repository_is(
    world: World,
) -> None:
    await world.pull_requests_everywhere()

    await world.remove("A1", "acme")
    assert await world.shown_runs("alice", "A1") is None
    await _all_is_as_the_model_says(world)
    await world.add("A1", "acme")
    await world.sync("alice")
    # The same owner has it back, and its history with it.
    assert len(await world.shown_runs("alice", "A1") or []) == 1
    await _all_is_as_the_model_says(world)

    await world.suspend("acme")
    assert await world.shown_runs("alice", "S") is None
    assert await world.shown_runs("bob", "S") is None
    assert len(await world.shown_runs("bob", "B1") or []) == 1
    await _all_is_as_the_model_says(world)

    world.wait(46)
    assert await world.shown_runs("bob", "B1") is None
    await _all_is_as_the_model_says(world)

    await world.sync("bob")
    await world.uninstall("globex")
    assert await world.shown_runs("bob", "B1") is None
    await _all_is_as_the_model_says(world)
    # Out of sight, not deleted.
    assert len(world.model.runs) == len(REPOS)


async def test_a_review_is_shown_like_any_other_run_and_stays_with_its_account(
    world: World,
) -> None:
    await _reviewed(world)
    await world.pull_requests_everywhere()
    accepted = [(r.repo, r.tenant) for r in world.model.runs if r.status == "queued"]
    assert accepted == [("A1", "acme"), ("S", "acme"), ("B1", "globex")]
    assert len(await world.shown_runs("alice", "A1") or []) == 1
    await _all_is_as_the_model_says(world)

    await world.move("A1", "globex")
    world.say("bob", "globex", "A1", "admin")
    await world.sync("bob")

    # Alice's review is not shown to bob, and bob does not pay for it.
    assert await world.shown_runs("bob", "A1") == []
    assert (world.model.reviews_used("acme"), world.model.reviews_used("globex")) == (
        2,
        1,
    )
    assert await world.give("bob", "A1") == 200
    assert await world.enable("bob", "A1") == 200
    for _ in range(REVIEWS_PER_ACCOUNT - 1):
        assert await world.pull_request("A1", "globex") == "queued"
    assert await world.pull_request("A1", "globex") == "quota_blocked"
    await _all_is_as_the_model_says(world)

    # Only the account of globex has used up its reviews.
    assert await world.pull_request("B1", "globex") == "quota_blocked"
    assert await world.pull_request("S", "acme") == "queued"
    await _all_is_as_the_model_says(world)


# --- Many things, one after the other -------------------------------------------------


@pytest.mark.parametrize("seed", WALK_SEEDS)
async def test_a_walk_of_random_events_never_shows_anybody_too_much(
    world: World, seed: int
) -> None:
    """Ten walks of twelve events each, chosen by a seeded generator. After
    every event, every actor asks every address and the answers are
    compared with the model.

    A failure names the seed and the events so far: run this one test again
    and it happens again, the same way.
    """
    rng = walk_generator(seed)
    trail: list[str] = []
    happened = []
    for step in range(WALK_STEPS):
        happening = choose(rng, world.model)
        happened.append(happening)
        trail.append(describe(happening))
        await apply(world, happening)

        problems = await world.problems()
        # And the table itself: no row written that should not be there,
        # none left that should be gone.
        problems += await world.stored_problems()
        # Pull requests are opened everywhere, all the time, and wherever
        # somebody can agree to a review, they do. Whoever sees a repository
        # now sees the runs of its present owner's time.
        await world.agree_everywhere()
        await world.pull_requests_everywhere()
        problems += await world.run_problems()

        assert problems == [], f"seed {seed}, step {step + 1}: {' -> '.join(trail)}"
    # The walk that ran is the walk the seed stands for.
    assert happened == planned_walk(seed)
    assert set(world.tokens) == set(PEOPLE)
