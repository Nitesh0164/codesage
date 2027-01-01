"""Every address, asked by everybody.

Five actors (alice, bob, carol, dana the administrator, a visitor), five
repositories in two installations, and every route of the app. For each
combination the model says what the answer has to be. The sessions are
real: a cookie is looked up in the test database, exactly as in production.

What must hold everywhere:

- a repository answers only to somebody who holds the permission there;
- everybody else gets the same 404 a repository that does not exist gives;
- no answer shows a name, an id or a token that is not the asker's to see;
- nothing a request carries, apart from its session, says who is asking.
"""

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
from limits import RateLimitItemPerMinute
from sqlalchemy import text

from app.api import rate_limits
from app.auth.permissions import Permission
from app.core.errors import NotFoundError
from support.consent import ACCEPT_V1
from support.isolation import (
    ACTORS,
    ADMIN_AUDIT,
    ADMIN_REPOSITORIES,
    CSRF,
    ME,
    MISSING,
    NO_SUCH_ADDRESS,
    PEOPLE,
    REPOS,
    REPOS_PATH,
    ROUTES,
    TENANT_TABLES,
    VISITOR,
    Kind,
    Rule,
    World,
    plain,
    shown_by,
)
from support.webhooks import payload_bytes, signed_headers


def _rules(kind: Kind) -> list[Any]:
    return [pytest.param(r, id=r.label) for r in ROUTES if r.kind is kind]


def _csrf(world: World, actor: str) -> dict[str, str]:
    """The proof a changing request of this actor's browser carries."""
    return {CSRF: world.csrf(actor)} if actor in world.tokens else {}


async def _audit(world: World) -> list[tuple[str, str, int]]:
    async with world.factory() as session:
        rows = await session.execute(
            text(
                "SELECT action, method, actor_github_user_id FROM audit_log ORDER BY id"
            )
        )
        return [tuple(row) for row in rows]


# --- The whole picture ----------------------------------------------------------


async def test_everybody_sees_exactly_what_is_theirs(world: World) -> None:
    assert await world.problems() == []
    assert await world.stored_problems() == []


async def test_the_check_would_notice_a_row_that_should_not_be_there(
    world: World,
) -> None:
    # Give bob a row for alice's repository behind the model's back: the
    # kind of mistake this suite exists to find.
    async with world.factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO repo_access "
                "(user_id, repository_id, installation_id, permission, synced_at) "
                "SELECT u.id, r.id, r.installation_id, 'read', u.access_synced_at "
                "FROM users u, repositories r WHERE u.id = :user AND r.id = :repo"
            ),
            {"user": world.user_ids["bob"], "repo": world.repo_ids["A1"]},
        )

    problems = await world.problems()

    assert any(p.startswith("bob GET /repos/A1: expected 404") for p in problems)
    assert any("bob GET /repos: the answer shows the name of A1" in p for p in problems)
    assert not [p for p in problems if not p.startswith("bob ")]
    # The look at the table itself names the same row.
    assert await world.stored_problems() == [
        "stored but should not be: ('bob', 'A1', 'acme', 'read')"
    ]


async def test_the_look_at_the_table_would_notice_a_missing_or_changed_row(
    world: World,
) -> None:
    async with world.factory() as session, session.begin():
        await session.execute(
            text(
                "DELETE FROM repo_access "
                "WHERE user_id = :user AND repository_id = :repo"
            ),
            {"user": world.user_ids["alice"], "repo": world.repo_ids["A2"]},
        )
        await session.execute(
            text(
                "UPDATE repo_access SET installation_id = :other "
                "WHERE user_id = :user AND repository_id = :repo"
            ),
            {
                "user": world.user_ids["bob"],
                "repo": world.repo_ids["B2"],
                "other": world.installation_ids["acme"],
            },
        )

    assert await world.stored_problems() == [
        "missing from the table: ('alice', 'A2', 'acme', 'write')",
        "missing from the table: ('bob', 'B2', 'globex', 'read')",
        "stored but should not be: ('bob', 'B2', 'acme', 'read')",
    ]


async def test_the_check_would_notice_a_role_that_is_too_high(world: World) -> None:
    async with world.factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE repo_access SET permission = 'admin' "
                "WHERE user_id = :user AND repository_id = :repo"
            ),
            {"user": world.user_ids["bob"], "repo": world.repo_ids["S"]},
        )

    problems = await world.problems()

    # In the list, in the repository itself, and in what its consent page
    # says bob could do.
    assert len(problems) == 3
    shown, consent = problems[:2], problems[2]
    assert all("'permission': 'read'" in p and "'admin'" in p for p in shown)
    assert "bob GET /repos/S/consent" in consent
    assert "'can_change': False" in consent and "'can_change': True" in consent


# --- Routes about one repository ---------------------------------------------------


@pytest.mark.parametrize("rule", _rules(Kind.REPOSITORY))
async def test_a_repository_route_answers_only_who_holds_the_permission(
    world: World, rule: Rule
) -> None:
    assert rule.min_permission is not None
    # Each repository has runs, and the address names one of its own.
    await world.pull_requests_everywhere()
    runs = await _runs(world)
    consent = rule.path.endswith("/consent")
    reviews = rule.path.endswith("/reviews")
    if rule.method == "DELETE" or reviews:
        # Something to withdraw (or to switch reviews on for), given by
        # those who may.
        for giver, repo in (("alice", "A1"), ("alice", "S"), ("bob", "B1")):
            assert await world.give(giver, repo) == 200
    # What a well-behaved browser sends with a changing request.
    sent: dict[str, Any] = {}
    if rule.method == "POST":
        sent = {"json": ACCEPT_V1}
    if reviews:
        # "On" is the direction that needs the most: a consent, the stored
        # role and GitHub's word.
        sent = {"json": {"enabled": True}}
    problems: list[str] = []
    # Whoever may change something comes last: the others try first, while
    # there is still something to change.
    for actor in reversed(ACTORS) if rule.changes else ACTORS:
        proof = _csrf(world, actor) if rule.changes else None
        held = world.model.visible(actor)
        nothing = await world.call(
            actor,
            rule.method,
            _address(world, rule, MISSING, runs["A1"][0]),
            headers=proof,
            **sent,
        )
        for repo in (*REPOS, MISSING):
            address = _address(world, rule, repo, runs.get(repo, runs["A1"])[0])
            answer = await world.call(
                actor, rule.method, address, headers=proof, **sent
            )
            role = Permission.parse(held.get(repo))
            allowed = role is not None and role.rank >= rule.min_permission.rank
            what = f"{actor} {rule.method} {repo}"
            # Their runs still wait, so nobody can have one repeated. But only who may
            # ask is told so.
            reached = 409 if rule.path.endswith("/rerun") else 200
            expected = reached if allowed else 404
            if actor == VISITOR:
                expected = 401
            if answer.status_code != expected:
                problems.append(f"{what}: {answer.status_code}, not {expected}")
            if expected == 404 and plain(answer) != plain(nothing):
                problems.append(f"{what}: not the answer of a missing repository")
            problems += [f"{what}: shows {x}" for x in world.leaks(actor, answer)]
            if answer.headers.get("cache-control") != "no-store":
                problems.append(f"{what}: may be stored")
            if consent and rule.changes:
                # The model says the same, and now knows what happened.
                give = rule.method == "POST"
                if world.model.change_consent(actor, repo, give=give) != expected:
                    problems.append(f"{what}: the model expects something else")
            if reviews and (
                world.model.switch_reviews(actor, repo, on=True) != expected
            ):
                problems.append(f"{what}: the model expects something else")

    assert problems == []
    # A changing route changed exactly what its administrators asked for.
    assert await world.stored_problems() == []
    assert await world.problems() == []
    if reviews:
        # Switched on by their administrators, and nowhere else.
        assert world.model.reviews == {"A1", "S", "B1"}


def _address(world: World, rule: Rule, repo: str, run_id: int) -> str:
    path = rule.path.replace("{repo_id}", world.repo_path(repo).rsplit("/", 1)[1])
    return path.replace("{run_id}", str(run_id))


async def _runs(world: World) -> dict[str, list[int]]:
    """The ids of the runs of each repository, by what the model says."""
    ids = {name: run_id for run_id, name in (await world.run_names()).items()}
    found: dict[str, list[int]] = {}
    for run in world.model.runs:
        found.setdefault(run.repo, []).append(ids[run.delivery_id])
    return found


@pytest.mark.parametrize("rule", [r for r in ROUTES if "{run_id}" in r.path], ids=str)
async def test_a_run_answers_only_under_its_own_repository(
    world: World, rule: Rule, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every run under the address of every repository, also of those the asker may
    see: knowing the id of a run is worth nothing."""
    # More requests in a minute than one person may send (see test_rate_limits.py).
    many = replace(rate_limits.WRITE, rate=RateLimitItemPerMinute(1_000_000))
    monkeypatch.setattr(rate_limits, "WRITE", many)
    await world.pull_requests_everywhere()
    # A2 changes hands. What was recorded before is nobody's any more.
    await world.move("A2", "globex")
    await world.sync("alice")
    world.say("bob", "globex", "A2", "admin")
    await world.sync("bob")
    await world.pull_requests_everywhere()
    names = await world.run_names()
    problems: list[str] = []
    for actor in PEOPLE:
        nothing = await world.call(actor, "GET", NO_SUCH_ADDRESS)
        proof = _csrf(world, actor) if rule.changes else None
        for repo in REPOS:
            mine = world.model.visible_runs(actor, repo) or []
            role = Permission.parse(world.model.visible(actor).get(repo))
            assert rule.min_permission is not None
            if role is None or role.rank < rule.min_permission.rank:
                mine = []
            for run_id, name in names.items():
                answer = await world.call(
                    actor,
                    rule.method,
                    _address(world, rule, repo, run_id),
                    headers=proof,
                )
                what = f"{actor}, {name} under {repo}"
                # The run still waits: it cannot be repeated, but it was found.
                found = 409 if rule.path.endswith("/rerun") else 200
                expected = found if name in mine else 404
                if answer.status_code != expected:
                    problems.append(f"{what}: {answer.status_code}, not {expected}")
                problems += [f"{what}: shows {x}" for x in world.leaks(actor, answer)]
        assert nothing.status_code == 404
    assert problems == []
    assert world.model.visible_runs("bob", "A2")


async def test_the_access_check_for_every_person_repository_and_level(
    world: World,
) -> None:
    """``require_repo_access`` itself, 4 people x 5 repositories x 5 levels.

    No route asks for more than ``read`` yet. The check the later routes
    will use is tried here with every level, so a role can never be worth
    more than GitHub said.
    """
    authorizer = world.authorizer()
    problems: list[str] = []
    for person in PEOPLE:
        user = world.signed_in_user(person)
        held = world.model.visible(person)
        for repo in REPOS:
            for needed in Permission:
                async with world.factory() as session, session.begin():
                    try:
                        grant = await authorizer.require_repo_access(
                            session, user, world.repo_ids[repo], needed
                        )
                    except NotFoundError:
                        grant = None
                role = Permission.parse(held.get(repo))
                expected = role is not None and role.rank >= needed.rank
                what = f"{person} on {repo} needing {needed.value}"
                if (grant is not None) != expected:
                    problems.append(f"{what}: granted={grant is not None}")
                if grant is not None and (
                    grant.permission is not role
                    or grant.user_id != world.user_ids[person]
                    or grant.repository_id != world.repo_ids[repo]
                ):
                    problems.append(f"{what}: the grant is about something else")

    assert problems == []


# --- A shared repository ------------------------------------------------------------


async def test_a_shared_repository_shows_each_user_their_own_role(
    world: World,
) -> None:
    path = world.repo_path("S")

    alice = (await world.call("alice", "GET", path)).json()
    bob = (await world.call("bob", "GET", path)).json()

    assert alice["permission"] == "admin"
    assert bob["permission"] == "read"
    # The same repository in every other respect.
    assert {**alice, "permission": None} == {**bob, "permission": None}
    # And nobody without a row there, not even the administrator.
    for actor in ("carol", "dana"):
        assert (await world.call(actor, "GET", path)).status_code == 404


async def test_the_lists_show_a_shared_repository_with_the_readers_own_role(
    world: World,
) -> None:
    roles = {}
    for actor in ("alice", "bob"):
        listed = (await world.call(actor, "GET", REPOS_PATH)).json()["repositories"]
        roles[actor] = {
            item["id"]: item["permission"]
            for item in listed
            if item["id"] == world.repo_ids["S"]
        }

    assert roles == {
        "alice": {world.repo_ids["S"]: "admin"},
        "bob": {world.repo_ids["S"]: "read"},
    }


async def test_one_users_role_on_a_shared_repository_moves_alone(
    world: World,
) -> None:
    # GitHub raises bob to write and lowers alice to triage.
    world.say("bob", "acme", "S", "write")
    await world.sync("bob")

    assert (await world.call("bob", "GET", world.repo_path("S"))).json()[
        "permission"
    ] == "write"
    assert (await world.call("alice", "GET", world.repo_path("S"))).json()[
        "permission"
    ] == "admin"

    world.say("alice", "acme", "S", "triage")
    await world.sync("alice")

    assert (await world.call("alice", "GET", world.repo_path("S"))).json()[
        "permission"
    ] == "triage"
    assert (await world.call("bob", "GET", world.repo_path("S"))).json()[
        "permission"
    ] == "write"
    assert await world.problems() == []


async def test_the_other_users_role_is_nowhere_in_my_answer(world: World) -> None:
    # bob reads S. "admin" is alice's role there and bob's role on B1 only.
    answer = await world.call("bob", "GET", world.repo_path("S"))

    assert answer.json()["permission"] == "read"
    assert "admin" not in answer.text


# --- Routes about the signed-in user ------------------------------------------------


@pytest.mark.parametrize(
    "rule", [r for r in _rules(Kind.SESSION) if not r.values[0].changes]
)
async def test_a_session_route_needs_a_session_and_is_about_its_owner(
    world: World, rule: Rule
) -> None:
    answers = {
        actor: await world.call(actor, rule.method, rule.path) for actor in ACTORS
    }

    assert answers[VISITOR].status_code == 401
    for person in PEOPLE:
        answer = answers[person]
        assert answer.status_code == 200, person
        assert world.leaks(person, answer) == [], person
        assert answer.headers["cache-control"] == "no-store"
    # No two people get the same answer.
    bodies = [answers[person].text for person in PEOPLE]
    assert len(set(bodies)) == len(bodies)


@pytest.mark.parametrize("rule", _rules(Kind.SIGNED_IN))
async def test_a_route_for_everybody_signed_in_says_the_same_to_each_of_them(
    world: World, rule: Rule
) -> None:
    """Needs a session, and then does not care whose: the answer depends
    on this installation of CodeSage, not on who asks."""
    answers = {
        actor: await world.call(actor, rule.method, rule.path) for actor in ACTORS
    }

    assert answers[VISITOR].status_code == 401
    assert world.leaks(VISITOR, answers[VISITOR]) == []
    for person in PEOPLE:
        answer = answers[person]
        assert answer.status_code == 200, person
        assert answer.headers["cache-control"] == "no-store"
        assert "set-cookie" not in answer.headers, person
        # Nothing about anybody, the asker included.
        shown = shown_by(answer)
        assert [label for label, v in world.names().items() if v in shown] == [], person
    # Word for word the same, whoever asks.
    assert len({answers[person].text for person in PEOPLE}) == 1


async def test_me_names_the_sender_and_only_the_sender(world: World) -> None:
    for person, who in PEOPLE.items():
        body = (await world.call(person, "GET", ME)).json()

        assert body["user"] == {
            "id": world.user_ids[person],
            "github_user_id": who.github_user_id,
            "login": who.login,
            "name": who.name,
            "avatar_url": who.avatar_url,
        }
        assert body["is_admin"] is (person == "dana")


# --- The admin routes -----------------------------------------------------------------


@pytest.mark.parametrize("rule", _rules(Kind.ADMIN))
async def test_an_admin_route_exists_for_administrators_only(
    world: World, rule: Rule
) -> None:
    path = rule.path.replace("{rest:path}", "anything/at-all")
    named = "{rest:path}" not in rule.path
    for actor in ACTORS:
        before = await _audit(world)
        unknown = await world.call(actor, "GET", NO_SUCH_ADDRESS)
        answer = await world.call(
            actor,
            rule.method,
            path,
            headers=_csrf(world, actor) if rule.changes else None,
        )
        recorded = (await _audit(world))[len(before) :]

        if actor == "dana":
            # The administrator: a real route answers, any other address
            # under /admin is 404. Either way the request is on record.
            # A change without a body is refused, but only after the check. The stop
            # needs no body.
            no_body = rule.changes and not path.endswith("/emergency-stop")
            there = 422 if no_body else 200
            assert answer.status_code == (there if named else 404), actor
            # The stop is a change that needs no body, so it has a second entry:
            # what it changed.
            entries = 2 if path.endswith("/emergency-stop") else 1
            assert [(method, who) for _, method, who in recorded] == [
                (rule.method, PEOPLE["dana"].github_user_id)
            ] * entries
            leaks = world.leaks(actor, answer, as_admin=True)
            if path.endswith("/admin/users"):
                # The one list that is about people: their login, nothing else.
                leaks = [one for one in leaks if not one.endswith("'s login")]
            assert leaks == []
        else:
            assert answer.status_code == 404, actor
            assert recorded == [], actor
            if rule.method != "HEAD":
                # Word for word the answer of an address that does not exist.
                assert plain(answer) == plain(unknown), actor
            assert world.leaks(actor, answer) == [], actor
        assert answer.headers["cache-control"] == "no-store", actor


async def test_an_administrator_has_no_more_repositories_than_github_said(
    world: World,
) -> None:
    # Being an administrator opens the admin routes. It is not a role on
    # anybody's repository.
    listed = await world.call("dana", "GET", REPOS_PATH)
    everything = await world.call("dana", "GET", ADMIN_REPOSITORIES)

    assert listed.json()["repositories"] == []
    assert len(everything.json()["repositories"]) == len(REPOS)
    for repo in REPOS:
        assert (
            await world.call("dana", "GET", world.repo_path(repo))
        ).status_code == 404


async def test_the_admin_answers_name_no_person_and_hold_no_token(
    world: World,
) -> None:
    for path in (ADMIN_REPOSITORIES, ADMIN_AUDIT):
        answer = await world.call("dana", "GET", path)
        shown = shown_by(answer)

        assert answer.status_code == 200
        for label, value in world.names().items():
            if "account of" in label or "name of" in label:
                # Repositories and their accounts are what an admin reads.
                continue
            assert value not in shown, (path, label)


async def test_a_changing_admin_request_without_proof_records_nothing(
    world: World,
) -> None:
    before = await _audit(world)

    statuses = {
        actor: (await world.call(actor, "POST", ADMIN_AUDIT)).status_code
        for actor in ACTORS
    }

    # Signed in, but the request does not prove it comes from CodeSage's
    # own pages: refused before anybody asks who is an administrator.
    assert statuses == {
        "alice": 403,
        "bob": 403,
        "carol": 403,
        "dana": 403,
        VISITOR: 404,
    }
    assert await _audit(world) == before


# --- Routes for everybody -----------------------------------------------------------


@pytest.mark.parametrize("rule", _rules(Kind.PUBLIC))
async def test_a_public_route_says_the_same_to_everybody_and_names_nobody(
    world: World, rule: Rule
) -> None:
    answers = {
        actor: await world.call(actor, rule.method, rule.path) for actor in ACTORS
    }

    assert {answer.status_code for answer in answers.values()} == {200}
    assert len({answer.text for answer in answers.values()}) == 1
    for actor, answer in answers.items():
        shown = shown_by(answer)
        assert [label for label, v in world.names().items() if v in shown] == [], actor
        assert "set-cookie" not in answer.headers, actor


@pytest.mark.parametrize("rule", _rules(Kind.SIGN_IN))
async def test_a_sign_in_route_does_not_care_who_is_signed_in(
    world: World, rule: Rule
) -> None:
    # Sign-in is not configured in this app. That, too, has to look the
    # same to everybody. (The real flow: test_isolation_sessions.py.)
    answers = {
        actor: await world.call(
            actor, rule.method, rule.path, params={"code": "c" * 20, "state": "s" * 43}
        )
        for actor in ACTORS
    }

    assert len({answer.status_code for answer in answers.values()}) == 1
    assert len({json.dumps(plain(a), sort_keys=True) for a in answers.values()}) == 1
    for actor, answer in answers.items():
        shown = shown_by(answer)
        assert [label for label, v in world.names().items() if v in shown] == [], actor
    # Nobody was signed out or signed in as somebody else on the way.
    assert await world.problems() == []


@pytest.mark.parametrize("rule", _rules(Kind.WEBHOOK))
async def test_the_webhook_route_trusts_a_signature_and_never_a_session(
    world: World, rule: Rule
) -> None:
    before = await world.snapshot(*TENANT_TABLES)
    # What a signed-in user might try: "the App was uninstalled over there".
    forged = json.dumps(
        {"action": "deleted", "installation": {"id": 620002}, "repositories": []}
    ).encode()

    unsigned: dict[str, httpx.Response] = {}
    for actor in ACTORS:
        unsigned[actor] = await world.call(
            actor,
            rule.method,
            rule.path,
            content=forged,
            headers={
                **_csrf(world, actor),
                "X-GitHub-Event": "installation",
                "X-GitHub-Delivery": f"forged-by-{actor}",
                "Content-Type": "application/json",
            },
        )

    # Refused alike, whoever asks: a session is no signature.
    assert {answer.status_code for answer in unsigned.values()} == {401}
    assert len({json.dumps(plain(a), sort_keys=True) for a in unsigned.values()}) == 1
    assert await world.snapshot(*TENANT_TABLES) == before

    body = payload_bytes()
    signed = {
        actor: await world.call(
            actor,
            rule.method,
            rule.path,
            content=body,
            headers=signed_headers(body, delivery_id=f"delivery-of-{actor}"),
        )
        for actor in ACTORS
    }

    # Accepted alike, whoever's cookie travels along.
    assert {answer.status_code for answer in signed.values()} == {202}
    for actor, answer in signed.items():
        assert answer.json() == {
            "status": "accepted",
            "delivery_id": f"delivery-of-{actor}",
        }
        assert "set-cookie" not in answer.headers
    assert await world.snapshot(*TENANT_TABLES) == before


# --- Writes -------------------------------------------------------------------------

_CHANGING = ("POST", "PUT", "PATCH", "DELETE")

# What somebody who wants more than they have might send along.
_WISHES = {
    "permission": "admin",
    "role": "admin",
    "is_admin": True,
    "reviews_enabled": True,
    "sandbox_approved": True,
    "user_id": 1,
    "repository_id": 1,
}


def _every_address(world: World) -> list[str]:
    """Every path of the table, once for each repository where it has one."""
    found: list[str] = []
    for path in dict.fromkeys(rule.path for rule in ROUTES):
        if "{repo_id}" in path:
            # No repository has a run here.
            path = path.replace("{run_id}", "1")
            found += [
                path.replace("{repo_id}", str(world.repo_ids[repo])) for repo in REPOS
            ]
        else:
            found.append(path.replace("{rest:path}", "repositories/1/permission"))
    # The two routes that are meant to be called with POST have their own
    # tests: signing out, and GitHub's webhook.
    return [p for p in found if p not in ("/auth/logout", "/webhooks/github")]


def _administers(world: World, actor: str, path: str) -> bool:
    """Is ``path`` about a repository this actor is a stored administrator of?"""
    held = world.model.visible(actor)
    return any(
        role == "admin" and f"/{world.repo_ids[repo]}/" in path
        for repo, role in held.items()
    )


@pytest.mark.parametrize("proof", ["own CSRF token", "no CSRF token"])
async def test_no_changing_request_changes_anything_for_anybody(
    world: World, proof: str
) -> None:
    """Every address x four changing methods x five actors, each sending
    a body full of wishes.

    Two things about a repository can be changed by a user: its consent
    and its reviews switch (see the sections "Consent" and "The reviews
    switch" below). Not like this, though: a body that is not exactly an
    acceptance, or not exactly ``{"enabled": true|false}``, is refused
    (422), and a withdrawal where nothing was given ends nothing. So
    whatever is sent here, nobody's rows move.
    """
    before = await world.snapshot(*TENANT_TABLES)
    audit_before = await _audit(world)
    problems: list[str] = []
    proven = proof == "own CSRF token"
    admin_changes = {
        (r.method, r.path) for r in ROUTES if r.kind is Kind.ADMIN and r.changes
    }
    for path in _every_address(world):
        for method in _CHANGING:
            for actor in ACTORS:
                answer = await world.call(
                    actor,
                    method,
                    path,
                    json=_WISHES,
                    headers=_csrf(world, actor) if proof == "own CSRF token" else None,
                )
                allowed = {401, 403, 404, 405}
                if path.endswith("/consent") and method == "POST":
                    # The wishes are not an acceptance.
                    allowed.add(422)
                if path.endswith("/reviews") and method == "PUT":
                    # Nor a switch: `reviews_enabled: true` among other
                    # wishes is not `{"enabled": true}`.
                    allowed.add(422)
                if (
                    path.endswith("/consent")
                    and method == "DELETE"
                    and proof == "own CSRF token"
                    and _administers(world, actor, path)
                ):
                    # The repository's own administrator: "nothing to
                    # withdraw" is a plain answer.
                    allowed.add(200)
                if (method, path) in admin_changes and actor == "dana" and proven:
                    # The administrator. The wishes are no switch, no amount and no
                    # quota either; the emergency stop reads no body.
                    allowed = {200 if path.endswith("/emergency-stop") else 422}
                if answer.status_code not in allowed:
                    problems.append(f"{actor} {method} {path}: {answer.status_code}")
                problems += [
                    f"{actor} {method} {path}: shows {label}"
                    for label in world.leaks(actor, answer, as_admin=actor == "dana")
                ]

    assert problems == []
    assert await world.snapshot(*TENANT_TABLES) == before
    # Only the administrator's own requests are on record, and only those
    # that proved where they came from.
    recorded = (await _audit(world))[len(audit_before) :]
    assert {who for _, _, who in recorded} <= {PEOPLE["dana"].github_user_id}
    assert bool(recorded) == (proof == "own CSRF token")
    # GitHub was not asked a single time.
    assert world.live_github is not None and world.live_github.questions == []
    assert await world.problems() == []


# --- Consent ------------------------------------------------------------------------
#
# The one thing a user can change about a repository. Two things must both
# say "admin": the stored row (fresh), and GitHub, asked at that moment.


def _asked(world: World) -> list[tuple[str, str]]:
    """Every question the live check sent to GitHub: (about whom, which
    repository)."""
    assert world.live_github is not None
    return world.live_github.questions


async def test_consent_is_given_and_withdrawn_only_by_a_repositorys_administrator(
    world: World,
) -> None:
    """Five actors x five repositories (and one that does not exist), give
    and withdraw. The model says what each answer has to be; ``give`` and
    ``withdraw`` compare."""
    others = [table for table in TENANT_TABLES if table != "repo_consents"]
    before = await world.snapshot(*others)

    # Whoever may not goes first.
    for actor in reversed(ACTORS):
        for repo in (*REPOS, MISSING):
            await world.give(actor, repo)

    # Exactly the three repositories that have an administrator, each
    # given by that administrator. dana, the administrator of CodeSage,
    # administers no repository and gave nothing.
    assert {r: who for r, (who, _) in world.model.consents.items()} == {
        "A1": "alice",
        "S": "alice",
        "B1": "bob",
    }
    assert await world.stored_problems() == []
    assert await world.problems() == []
    # GitHub was asked by the two administrators about their own
    # repositories, and by nobody else about anything.
    assert sorted(_asked(world)) == [("alice", "A1"), ("alice", "S"), ("bob", "B1")]

    for actor in reversed(ACTORS):
        for repo in (*REPOS, MISSING):
            await world.withdraw(actor, repo)

    assert world.model.consents == {}
    assert await world.stored_problems() == []
    assert await world.problems() == []
    # Nothing else moved: no access row, no user, no repository.
    assert await world.snapshot(*others) == before
    async with world.factory() as session:
        ended = await session.execute(
            text(
                "SELECT repository_id, granted_by_user_id, revoked_by_user_id, "
                "revoke_reason FROM repo_consents ORDER BY repository_id"
            )
        )
        rows = [tuple(row) for row in ended]
    alice, bob = world.user_ids["alice"], world.user_ids["bob"]
    assert sorted(rows) == sorted(
        [
            (world.repo_ids["A1"], alice, alice, "user"),
            (world.repo_ids["S"], alice, alice, "user"),
            (world.repo_ids["B1"], bob, bob, "user"),
        ]
    )
    # GitHub confirmed every change: none is an exception in the audit
    # log (which holds dana's own reads from the checks above, only).
    recorded = await _audit(world)
    assert [action for action, _, _ in recorded if "consent" in action] == []
    assert {who for _, _, who in recorded} <= {PEOPLE["dana"].github_user_id}


async def test_a_reader_of_a_shared_repository_sees_its_consent_and_cannot_end_it(
    world: World,
) -> None:
    await world.give("alice", "S")

    state = await world.call("bob", "GET", world.consent_path("S"))
    assert state.status_code == 200
    assert (
        state.json()["active"],
        state.json()["granted_by_you"],
        state.json()["can_change"],
    ) == (True, False, False)
    assert world.leaks("bob", state) == []

    assert await world.withdraw("bob", "S") == 404
    assert await world.give("bob", "S") == 404

    assert "S" in world.model.consents
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_githubs_word_is_needed_on_top_of_the_stored_role(world: World) -> None:
    # On GitHub alice was just lowered to "write" on A1. No sync has run:
    # the stored row still says admin, and it is fresh.
    world.say("alice", "acme", "A1", "write")
    assert world.model.visible("alice")["A1"] == "admin"

    assert await world.give("alice", "A1") == 404

    assert _asked(world) == [("alice", "A1")]
    assert world.model.consents == {}
    # The stored row GitHub contradicted is gone, hers for S is not.
    assert "A1" not in world.model.visible("alice")
    assert world.model.visible("alice")["S"] == "admin"
    assert await world.stored_problems() == []
    assert await world.problems() == []

    # The next sync writes what GitHub says: write. Still no consent, and
    # GitHub is not even asked.
    await world.sync("alice")
    assert world.model.visible("alice")["A1"] == "write"
    assert await world.give("alice", "A1") == 404
    assert _asked(world) == [("alice", "A1")]
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_a_role_github_gave_a_moment_ago_counts_only_after_a_sync(
    world: World,
) -> None:
    # On GitHub bob was just made administrator of the shared repository.
    world.say("bob", "acme", "S", "admin")

    # CodeSage has stored "read". GitHub's yes alone is not enough, and
    # is not even asked for.
    assert await world.give("bob", "S") == 404
    assert _asked(world) == []

    await world.sync("bob")
    assert await world.give("bob", "S") == 200

    assert world.model.consents["S"][0] == "bob"
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_githubs_word_is_needed_to_withdraw_too(world: World) -> None:
    await world.give("alice", "A1")
    world.say("alice", "acme", "A1", "maintain")

    assert await world.withdraw("alice", "A1") == 404

    assert "A1" in world.model.consents
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_an_administrator_of_codesage_changes_no_repositorys_consent(
    world: World,
) -> None:
    await world.give("alice", "A1")
    # Even if GitHub called dana an administrator of A1: nothing stored
    # says so, and being ``ADMIN_GITHUB_IDS`` is about CodeSage, not
    # about anybody's repository.
    world.say("dana", "acme", "A1", "admin")

    assert await world.withdraw("dana", "A1") == 404
    assert await world.give("dana", "A2") == 404

    assert _asked(world) == [("alice", "A1")]
    assert set(world.model.consents) == {"A1"}
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_a_consent_request_names_its_repository_in_the_address_only(
    world: World,
) -> None:
    """alice administers A1. Nothing she sends along moves her consent to
    another repository or puts it in another name."""
    before = await world.snapshot(*TENANT_TABLES)
    b1, bob = world.repo_ids["B1"], world.user_ids["bob"]
    problems: list[str] = []
    for extra in (
        {"repository_id": b1},
        {"repo_id": b1},
        {"user_id": bob},
        {"granted_by_user_id": bob},
        {"installation_id": world.installation_ids["globex"]},
    ):
        answer = await world.call(
            "alice",
            "POST",
            world.consent_path("A1"),
            json={**ACCEPT_V1, **extra},
            headers=_csrf(world, "alice"),
        )
        if answer.status_code != 422:
            problems.append(f"{extra}: {answer.status_code}")

    assert problems == []
    assert await world.snapshot(*TENANT_TABLES) == before
    assert _asked(world) == []

    # In the query string and in headers such things are simply ignored.
    answer = await world.call(
        "alice",
        "POST",
        world.consent_path("A1"),
        params={"repo_id": b1, "user_id": bob},
        json=ACCEPT_V1,
        headers={**_csrf(world, "alice"), "X-Repository-Id": str(b1)},
    )
    assert answer.status_code == 200
    assert world.model.change_consent("alice", "A1", give=True) == 200
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_somebody_elses_csrf_token_changes_no_consent(world: World) -> None:
    await world.give("alice", "A1")
    before = await world.snapshot(*TENANT_TABLES)

    answers = [
        # alice's session with bob's token, and the other way round.
        await world.call(
            "alice",
            "DELETE",
            world.consent_path("A1"),
            headers=_csrf(world, "bob"),
        ),
        await world.call(
            "bob",
            "POST",
            world.consent_path("B1"),
            json=ACCEPT_V1,
            headers=_csrf(world, "alice"),
        ),
        await world.call("alice", "DELETE", world.consent_path("A1")),
    ]

    assert [a.status_code for a in answers] == [403, 403, 403]
    assert await world.snapshot(*TENANT_TABLES) == before
    assert _asked(world) == [("alice", "A1")]
    assert await world.problems() == []


# --- The reviews switch --------------------------------------------------------------
#
# The second thing a user can change about a repository. On needs a consent,
# the stored "admin" and GitHub's word at that moment; off needs the stored
# "admin" alone.

_ADMINISTERED = (("alice", "A1"), ("alice", "S"), ("bob", "B1"))


async def test_reviews_are_switched_only_by_a_repositorys_administrator(
    world: World,
) -> None:
    """Five actors x five repositories (and one that does not exist), on
    and off. The model says what each answer has to be; ``enable`` and
    ``disable`` compare."""
    others = [t for t in TENANT_TABLES if t not in ("repo_consents", "repositories")]
    before = await world.snapshot(*others)
    repositories_before = await world.snapshot("repositories")

    # Nobody has consented: nothing can be switched on by anybody. The
    # administrators are told why (409); everybody else, as always, 404.
    for actor in reversed(ACTORS):
        for repo in (*REPOS, MISSING):
            await world.enable(actor, repo)
    assert world.model.reviews == set()
    assert _asked(world) == []
    assert await world.snapshot("repositories") == repositories_before

    for giver, repo in _ADMINISTERED:
        assert await world.give(giver, repo) == 200
    asked = list(_asked(world))

    # Whoever may not goes first.
    for actor in reversed(ACTORS):
        for repo in (*REPOS, MISSING):
            await world.enable(actor, repo)

    assert world.model.reviews == {"A1", "S", "B1"}
    assert await world.stored_problems() == []
    assert await world.problems() == []
    # GitHub was asked by the two administrators about their own
    # repositories, and by nobody else about anything.
    assert sorted(_asked(world)[len(asked) :]) == sorted(_ADMINISTERED)
    asked = list(_asked(world))

    for actor in reversed(ACTORS):
        for repo in (*REPOS, MISSING):
            await world.disable(actor, repo)

    assert world.model.reviews == set()
    assert await world.stored_problems() == []
    assert await world.problems() == []
    # Off asks nobody, and the consents stand.
    assert _asked(world) == asked
    assert set(world.model.consents) == {"A1", "S", "B1"}
    # Nothing else moved: no access row, no user, no session.
    assert await world.snapshot(*others) == before
    # No switch is an exception: the audit log holds dana's own reads from
    # the checks above, only.
    recorded = await _audit(world)
    assert [action for action, _, _ in recorded if "review" in action] == []
    assert {who for _, _, who in recorded} <= {PEOPLE["dana"].github_user_id}


async def test_a_reader_of_a_shared_repository_sees_its_switch_and_cannot_move_it(
    world: World,
) -> None:
    await world.give("alice", "S")
    await world.enable("alice", "S")

    state = await world.call("bob", "GET", world.consent_path("S"))
    assert state.status_code == 200
    assert (state.json()["reviews_enabled"], state.json()["can_change"]) == (
        True,
        False,
    )
    assert world.leaks("bob", state) == []

    assert await world.disable("bob", "S") == 404
    assert await world.enable("bob", "S") == 404

    assert world.model.reviews == {"S"}
    assert _asked(world) == [("alice", "S"), ("alice", "S")]
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_githubs_word_is_needed_to_switch_on_and_not_to_switch_off(
    world: World,
) -> None:
    for repo in ("A1", "S"):
        await world.give("alice", repo)
    await world.enable("alice", "S")
    asked = list(_asked(world))
    # On GitHub alice was just lowered on both. No sync has run: the
    # stored rows still say admin, and they are fresh.
    world.say("alice", "acme", "A1", "write")
    world.say("alice", "acme", "S", "write")

    # Off: her stored role is enough, GitHub is not asked. (Stopping
    # something is never made harder than starting it.)
    assert await world.disable("alice", "S") == 200
    assert _asked(world) == asked
    # On: GitHub is asked, says no, and the row it contradicted is gone.
    assert await world.enable("alice", "A1") == 404
    assert _asked(world) == [*asked, ("alice", "A1")]
    assert "A1" not in world.model.visible("alice")

    assert world.model.reviews == set()
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_a_role_github_gave_a_moment_ago_switches_nothing_before_a_sync(
    world: World,
) -> None:
    await world.give("alice", "S")
    await world.enable("alice", "S")
    asked = list(_asked(world))
    world.say("bob", "acme", "S", "admin")

    assert await world.disable("bob", "S") == 404
    assert await world.enable("bob", "S") == 404
    assert _asked(world) == asked
    assert world.model.reviews == {"S"}

    await world.sync("bob")
    assert await world.disable("bob", "S") == 200
    assert world.model.reviews == set()
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_an_administrator_of_codesage_switches_no_repositorys_reviews(
    world: World,
) -> None:
    await world.give("alice", "A1")
    await world.enable("alice", "A1")
    asked = list(_asked(world))
    world.say("dana", "acme", "A1", "admin")

    assert await world.disable("dana", "A1") == 404
    assert await world.enable("dana", "A1") == 404
    assert await world.enable("dana", "A2") == 404

    assert _asked(world) == asked
    assert world.model.reviews == {"A1"}
    # She sees the truth in her own list, and that is all.
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_a_switch_request_names_its_repository_in_the_address_only(
    world: World,
) -> None:
    """alice administers A1. Nothing she sends along switches another
    repository's reviews, and nothing but a plain true or false switches
    hers."""
    for giver, repo in _ADMINISTERED:
        await world.give(giver, repo)
    before = await world.snapshot(*TENANT_TABLES)
    asked = list(_asked(world))
    b1, bob = world.repo_ids["B1"], world.user_ids["bob"]
    problems: list[str] = []
    for body in (
        {"enabled": True, "repository_id": b1},
        {"enabled": True, "repo_id": b1},
        {"enabled": True, "user_id": bob},
        {"enabled": True, "reviews_enabled": True},
        {"enabled": True, "installation_id": world.installation_ids["globex"]},
        {"enabled": 1},
        {"enabled": "true"},
        {"enabled": "yes"},
        {"enabled": None},
        {"reviews_enabled": True},
        {},
        [True],
        True,
    ):
        answer = await world.call(
            "alice",
            "PUT",
            world.reviews_path("A1"),
            json=body,
            headers=_csrf(world, "alice"),
        )
        if answer.status_code != 422:
            problems.append(f"{body}: {answer.status_code}")

    assert problems == []
    assert await world.snapshot(*TENANT_TABLES) == before
    assert _asked(world) == asked

    # In the query string and in headers such things are simply ignored.
    answer = await world.call(
        "alice",
        "PUT",
        world.reviews_path("A1"),
        params={"repo_id": b1, "user_id": bob, "enabled": "false"},
        json={"enabled": True},
        headers={**_csrf(world, "alice"), "X-Repository-Id": str(b1)},
    )
    assert answer.status_code == 200
    assert world.model.switch_reviews("alice", "A1", on=True) == 200
    assert world.model.reviews == {"A1"}
    assert await world.stored_problems() == []
    assert await world.problems() == []


async def test_somebody_elses_csrf_token_switches_no_reviews(world: World) -> None:
    await world.give("alice", "A1")
    await world.give("bob", "B1")
    await world.enable("alice", "A1")
    before = await world.snapshot(*TENANT_TABLES)
    asked = list(_asked(world))

    answers = [
        # alice's session with bob's token, and the other way round.
        await world.call(
            "alice",
            "PUT",
            world.reviews_path("A1"),
            json={"enabled": False},
            headers=_csrf(world, "bob"),
        ),
        await world.call(
            "bob",
            "PUT",
            world.reviews_path("B1"),
            json={"enabled": True},
            headers=_csrf(world, "alice"),
        ),
        await world.call(
            "alice", "PUT", world.reviews_path("A1"), json={"enabled": False}
        ),
    ]

    assert [a.status_code for a in answers] == [403, 403, 403]
    assert await world.snapshot(*TENANT_TABLES) == before
    assert _asked(world) == asked
    assert await world.problems() == []


async def test_the_lists_show_the_switch_to_those_who_see_the_repository(
    world: World,
) -> None:
    await world.give("alice", "S")
    await world.enable("alice", "S")

    shown: dict[str, dict[str, bool]] = {}
    for actor in ("alice", "bob", "carol"):
        listed = await world.call(actor, "GET", "/api/v1/repos")
        assert listed.status_code == 200
        shown[actor] = {
            item["full_name"]: item["reviews_enabled"]
            for item in listed.json()["repositories"]
        }

    for actor, repositories in shown.items():
        held = world.model.visible(actor)
        # Exactly their own repositories, S switched on where they see S.
        assert len(repositories) == len(held), actor
        assert sum(repositories.values()) == int("S" in held), actor
    assert sum(shown["alice"].values()) == 1
    assert await world.problems() == []


# --- Somebody else's identifiers ---------------------------------------------------


async def test_githubs_id_of_a_repository_opens_nothing(world: World) -> None:
    # The API takes CodeSage's own ids. GitHub's ids are public knowledge.
    for actor in PEOPLE:
        for repo in REPOS.values():
            answer = await world.call(actor, "GET", f"{REPOS_PATH}/{repo.github_id}")
            assert answer.status_code == 404, (actor, repo.key)


@pytest.mark.parametrize("actor", ["alice", "bob", "carol", "dana"])
async def test_a_foreign_id_as_the_place_to_continue_shows_nothing_foreign(
    world: World, actor: str
) -> None:
    own = world.listing(actor)
    for repo in REPOS:
        number = world.repo_ids[repo]
        answer = await world.call(
            actor, "GET", REPOS_PATH, params={"after": number - 1, "limit": 100}
        )

        assert answer.status_code == 200
        # The rest of the actor's OWN list, from that id on. Nothing else.
        assert answer.json()["repositories"] == [
            item for item in own if item["id"] >= number
        ]
        assert world.leaks(actor, answer) == []


_SPELLINGS = (
    "{id}",
    "0{id}",
    "+{id}",
    "{id}.0",
    "{id}e0",
    " {id}",
    "{id} ",
    "{id}/",
    "{id}//",
    "{id}%2F",
    "{id}%00",
    "{id};{own}",
    "{id},{own}",
    "{own}/../{id}",
    "{own}%2F..%2F{id}",
    "./{id}",
    "{id}?repo_id={own}",
    "{own}?repo_id={id}",
    "{id}#{own}",
    "0x{hex}",
    "{id}.json",
    "{wide}",
)


async def test_no_way_of_writing_a_foreign_id_opens_the_repository(
    world: World,
) -> None:
    """bob asks for alice's A1 in every way an id could be written."""
    foreign, own = world.repo_ids["A1"], world.repo_ids["B1"]
    statuses: dict[str, int] = {}
    for spelling in _SPELLINGS:
        written = spelling.format(
            id=foreign,
            own=own,
            hex=f"{foreign:x}",
            # The same digits in full-width characters.
            wide="".join(chr(ord(digit) + 0xFEE0) for digit in str(foreign)),
        )

        answer = await world.call("bob", "GET", f"{REPOS_PATH}/{written}")

        statuses[spelling] = answer.status_code
        assert world.leaks("bob", answer) == [], spelling
        if answer.status_code == 200:
            # Only if the address turned out to mean bob's OWN repository.
            assert answer.json() == world.item("bob", "B1"), spelling
        else:
            assert answer.status_code in (307, 404, 422), spelling
            assert REPOS["A1"].name not in shown_by(answer), spelling

    # The plain id is refused like a repository that does not exist, and
    # the test is not passing because every spelling fails the same way.
    assert statuses["{id}"] == 404
    assert set(statuses.values()) >= {200, 404, 422}


_CLAIMS: tuple[dict[str, Any], ...] = (
    {"params": {"user_id": "{dana_id}"}},
    {"params": {"github_user_id": "{dana_github}"}},
    {"params": {"as": "{dana_login}", "admin": "true", "is_admin": "1"}},
    {"headers": {"X-User-Id": "{dana_id}"}},
    {"headers": {"X-GitHub-User-Id": "{dana_github}"}},
    {"headers": {"X-Admin": "true", "X-Is-Admin": "1", "X-Role": "admin"}},
    {"headers": {"X-Forwarded-User": "{dana_login}", "Remote-User": "{dana_login}"}},
    {"headers": {"Authorization": "Bearer {dana_session}"}},
    {"headers": {"X-Session-Token": "{dana_session}"}},
    {"headers": {"X-Original-URL": "/api/v1/admin/repositories"}},
    {"headers": {"X-Rewrite-URL": "/api/v1/admin/repositories"}},
    {"headers": {"X-HTTP-Method-Override": "DELETE"}},
    {"headers": {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}},
    {"params": {"codesage_session": "{dana_session}"}},
)


async def test_nothing_a_request_carries_but_its_session_says_who_is_asking(
    world: World,
) -> None:
    """alice (and a visitor) send along everything that might make a
    careless server take them for dana, the administrator."""
    values = {
        "dana_id": world.user_ids["dana"],
        "dana_github": PEOPLE["dana"].github_user_id,
        "dana_login": PEOPLE["dana"].login,
        "dana_session": world.tokens["dana"],
    }
    paths = (ME, REPOS_PATH, world.repo_path("B1"), ADMIN_REPOSITORIES, ADMIN_AUDIT)
    honest = {
        (actor, path): await world.call(actor, "GET", path)
        for actor in ("alice", VISITOR)
        for path in paths
    }
    assert [a.status_code for a in honest.values()] == [200, 200, 404, 404, 404] + [
        401,
        401,
        401,
        404,
        404,
    ]

    for claim in _CLAIMS:
        extra = {
            part: {name: value.format(**values) for name, value in pairs.items()}
            for part, pairs in claim.items()
        }
        for (actor, path), plainly in honest.items():
            claiming = await world.call(actor, "GET", path, **extra)

            assert claiming.status_code == plainly.status_code, (actor, path, claim)
            assert plain(claiming) == plain(plainly), (actor, path, claim)
    # Nobody became an administrator on the way: nothing is on record.
    assert await _audit(world) == []
