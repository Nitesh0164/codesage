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
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.auth.permissions import Permission
from app.core.errors import NotFoundError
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

    assert len(problems) == 2
    assert all("'permission': 'read'" in p and "'admin'" in p for p in problems)


# --- Routes about one repository ---------------------------------------------------


@pytest.mark.parametrize("rule", _rules(Kind.REPOSITORY))
async def test_a_repository_route_answers_only_who_holds_the_permission(
    world: World, rule: Rule
) -> None:
    assert rule.min_permission is not None
    problems: list[str] = []
    for actor in ACTORS:
        held = world.model.visible(actor)
        nothing = await world.call(actor, rule.method, _address(world, rule, MISSING))
        for repo in (*REPOS, MISSING):
            answer = await world.call(
                actor,
                rule.method,
                _address(world, rule, repo),
                headers=_csrf(world, actor) if rule.changes else None,
            )
            role = Permission.parse(held.get(repo))
            allowed = role is not None and role.rank >= rule.min_permission.rank
            what = f"{actor} {rule.method} {repo}"
            expected = 200 if allowed else 404
            if actor == VISITOR:
                expected = 401
            if answer.status_code != expected:
                problems.append(f"{what}: {answer.status_code}, not {expected}")
            if expected == 404 and plain(answer) != plain(nothing):
                problems.append(f"{what}: not the answer of a missing repository")
            problems += [f"{what}: shows {x}" for x in world.leaks(actor, answer)]
            if answer.headers.get("cache-control") != "no-store":
                problems.append(f"{what}: may be stored")

    assert problems == []


def _address(world: World, rule: Rule, repo: str) -> str:
    return rule.path.replace("{repo_id}", world.repo_path(repo).rsplit("/", 1)[1])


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
            assert answer.status_code == (200 if named else 404), actor
            assert [(method, who) for _, method, who in recorded] == [
                (rule.method, PEOPLE["dana"].github_user_id)
            ]
            assert world.leaks(actor, answer, as_admin=True) == []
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
            found += [
                path.replace("{repo_id}", str(world.repo_ids[repo])) for repo in REPOS
            ]
        else:
            found.append(path.replace("{rest:path}", "repositories/1/permission"))
    # The two routes that are meant to be called with POST have their own
    # tests: signing out, and GitHub's webhook.
    return [p for p in found if p not in ("/auth/logout", "/webhooks/github")]


@pytest.mark.parametrize("proof", ["own CSRF token", "no CSRF token"])
async def test_no_changing_request_changes_anything_for_anybody(
    world: World, proof: str
) -> None:
    """Every address x four changing methods x five actors.

    There is no route yet that lets a user change anything about a
    repository. This pins that down: whatever is sent, nobody's rows move.
    """
    before = await world.snapshot(*TENANT_TABLES)
    audit_before = await _audit(world)
    problems: list[str] = []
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
                if answer.status_code not in (401, 403, 404, 405):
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
