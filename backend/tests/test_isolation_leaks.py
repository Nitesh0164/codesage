"""What gets out, and where it could get mixed up.

- the log: no name, no token, and every line of a request belongs to the
  actor who sent that request;
- the database: every query a user's request sends for repositories is
  bound to that user's id, and no user's request reads a table of secrets;
- caches: no answer about a person may be stored anywhere;
- requests at the same time: each one gets its own answer.
"""

import asyncio
import json
import random
from typing import Any

import httpx
import pytest

from support.isolation import (
    ACTORS,
    ADMIN_AUDIT,
    ADMIN_REPOSITORIES,
    ME,
    MISSING,
    NO_SUCH_ADDRESS,
    PEOPLE,
    REPOS,
    REPOS_PATH,
    REQUEST_ID,
    ROUTES,
    VISITOR,
    World,
    plain,
    tables_of,
    user_filters,
)

# --- The log ------------------------------------------------------------------------


def _log_lines(world: World) -> list[dict[str, Any]]:
    lines = [line for line in world.log.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _misattributed(world: World) -> list[dict[str, Any]]:
    """Log lines that name a user other than the one who sent the request."""
    wrong = []
    for line in _log_lines(world):
        sender = world.senders.get(line.get("request_id", ""))
        if sender is None or "user_id" not in line:
            continue
        expected = world.user_ids.get(sender)
        if line["user_id"] != expected:
            wrong.append(line)
    return wrong


async def test_the_log_names_nobody_and_holds_no_token(world: World) -> None:
    # Everything once: every address as every actor, refusals included,
    # plus a sign-out, a revocation and a new sign-in.
    assert await world.problems() == []
    await world.sign_out("carol")
    await world.revoke("bob")
    await world.sign_in("bob")
    await world.sync("bob")
    assert await world.problems() == []

    log = world.log.getvalue()

    assert [label for label, value in world.names().items() if value in log] == []
    # The filter that blanks dangerous fields had nothing to do: no such
    # field was logged in the first place.
    assert "[REDACTED]" not in log
    events = {line["event"] for line in _log_lines(world)}
    assert {
        "request_finished",
        "repo_access_denied",
        "admin_access_denied",
        "admin_request",
        "user_signed_in",
        "access_synced",
    } <= events


async def test_every_log_line_of_a_request_is_about_its_sender(world: World) -> None:
    assert await world.problems() == []

    lines = _log_lines(world)
    with_user = [
        line
        for line in lines
        if line.get("request_id") in world.senders and "user_id" in line
    ]

    assert _misattributed(world) == []
    # Not vacuous: lines of all four people, and of the visitor (no user).
    assert {line["user_id"] for line in with_user} == {*world.user_ids.values(), None}
    # Every request of the check left its line.
    finished = [line for line in lines if line["event"] == "request_finished"]
    assert {line["request_id"] for line in finished} == set(world.senders)


async def test_a_refusal_is_logged_with_ids_and_a_reason_only(world: World) -> None:
    await world.call("bob", "GET", world.repo_path("A1"))

    (denied,) = [
        line for line in _log_lines(world) if line["event"] == "repo_access_denied"
    ]

    assert denied == {
        "event": "repo_access_denied",
        "user_id": world.user_ids["bob"],
        "repository_id": world.repo_ids["A1"],
        "needed": "read",
        "reason": "no_access_row",
        "request_id": denied["request_id"],
        "level": "info",
        "logger": "app.services.repo_authz",
        "timestamp": denied["timestamp"],
    }


# --- The database ---------------------------------------------------------------------

_SECRET_TABLES = {"user_credentials", "webhook_deliveries"}


async def test_every_repository_query_of_a_users_request_is_bound_to_that_user(
    world: World,
) -> None:
    """Listen to the SQL itself.

    While a user's request runs, every statement that touches
    ``repositories`` or ``repo_access`` must compare ``repo_access.user_id``
    with a value, and that value must be the id of the user who is asking.
    A query that forgot the filter would still return the right rows in a
    small test world by luck; this looks at the question, not the answer.
    """
    problems: list[str] = []
    checked = 0
    for actor in PEOPLE:
        own = world.user_ids[actor]
        for path in (REPOS_PATH, *(world.repo_path(r) for r in (*REPOS, MISSING))):
            with world.watching() as statements:
                await world.call(actor, "GET", path)
            for statement in statements:
                tables = tables_of(statement)
                if tables & _SECRET_TABLES or "audit_log" in tables:
                    problems.append(f"{actor} {path}: reads {sorted(tables)}")
                if not tables & {"repositories", "repo_access"}:
                    continue
                checked += 1
                bound_to = user_filters(statement)
                if not bound_to or set(bound_to) != {own}:
                    problems.append(
                        f"{actor} {path}: a repository query bound to {bound_to}, "
                        f"not to user {own}"
                    )

    assert problems == []
    # 4 people x 7 addresses, at least one such statement each.
    assert checked >= 28


async def test_a_repository_is_never_read_before_the_access_check(world: World) -> None:
    for actor in PEOPLE:
        for repo in REPOS:
            with world.watching() as statements:
                await world.call(actor, "GET", world.repo_path(repo))
            touching = [s for s in statements if "repo_access" in tables_of(s)]

            # The first statement about access is the row lock, on the
            # user's own row and on nothing else.
            assert touching, (actor, repo)
            first = touching[0]
            assert tables_of(first) == {"repo_access"}
            assert first.sql.rstrip().endswith("FOR SHARE")
            assert first.parameters == (world.user_ids[actor], world.repo_ids[repo])
            if repo not in world.model.visible(actor):
                # Refused: the repositories table was not even looked at.
                assert all("repositories" not in tables_of(s) for s in statements)


async def test_no_request_of_a_user_reads_stored_tokens(world: World) -> None:
    seen: set[str] = set()
    with world.watching() as statements:
        assert await world.problems() == []
    for statement in statements:
        seen |= tables_of(statement)

    # No ``user_credentials``: reading, also a repository's consent,
    # needs nobody's token.
    assert seen == {
        "sessions",
        "users",
        "repo_access",
        "repositories",
        "installations",
        "repo_consents",
        # Which consent text is in force: a version and a date.
        "consent_text_activations",
        "audit_log",
    }


async def test_a_consent_change_reads_the_askers_token_and_nobody_elses(
    world: World,
) -> None:
    """Giving and withdrawing ask GitHub with the user's own token: the
    one place where a user's request reads ``user_credentials``."""
    alice = world.user_ids["alice"]
    with world.watching() as statements:
        assert await world.give("alice", "A1") == 200
        assert await world.withdraw("alice", "A1") == 200

    about_tokens = [s for s in statements if "user_credentials" in tables_of(s)]
    # Once per change, and each time for alice alone.
    assert len(about_tokens) == 2
    assert {s.parameters for s in about_tokens} == {(alice,)}
    assert all(s.sql.lstrip().upper().startswith("SELECT") for s in about_tokens)
    # Nothing in the two answers' requests wrote to another tenant's rows:
    # the only writes are the consent itself.
    written = {
        table
        for s in statements
        if s.sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for table in tables_of(s)
    }
    assert written <= {"repo_consents", "sessions"}, written
    assert "repo_consents" in written


async def test_a_refused_consent_change_reads_no_token_at_all(world: World) -> None:
    with world.watching() as statements:
        # A reader, another tenant, an administrator of CodeSage, nobody.
        assert await world.give("bob", "S") == 404
        assert await world.give("bob", "A1") == 404
        assert await world.give("dana", "A1") == 404
        assert await world.give("visitor", "A1") == 401

    seen: set[str] = set()
    for statement in statements:
        seen |= tables_of(statement)
    assert "user_credentials" not in seen
    assert "repo_consents" not in seen


async def test_an_admin_request_reads_two_tables_of_data_and_no_secret(
    world: World,
) -> None:
    for path, expected in (
        # `repo_consents`: whether reviews may run is the gate's answer,
        # and the gate asks for a consent that counts.
        (
            ADMIN_REPOSITORIES,
            {
                "repositories",
                "installations",
                "repo_consents",
                "consent_text_activations",
            },
        ),
        (ADMIN_AUDIT, set()),
    ):
        with world.watching() as statements:
            answer = await world.call("dana", "GET", path)
        tables: set[str] = set()
        for statement in statements:
            tables |= tables_of(statement)

        assert answer.status_code == 200
        # The session lookup, the record of the request, and the data.
        assert tables == {"sessions", "users", "audit_log"} | expected


# --- Caches ---------------------------------------------------------------------------


async def test_no_answer_under_api_may_be_stored_and_no_read_sets_a_cookie(
    world: World,
) -> None:
    problems: list[str] = []
    paths = [
        ME,
        REPOS_PATH,
        world.repo_path("A1"),
        world.repo_path("B1"),
        world.repo_path(MISSING),
        f"{REPOS_PATH}/not-a-number",
        ADMIN_REPOSITORIES,
        ADMIN_AUDIT,
        NO_SUCH_ADDRESS,
    ]
    statuses: set[int] = set()
    for actor in ACTORS:
        for path in paths:
            for method in ("GET", "POST"):
                answer = await world.call(actor, method, path)
                statuses.add(answer.status_code)
                what = f"{actor} {method} {path} ({answer.status_code})"
                if answer.headers.get("cache-control") != "no-store":
                    problems.append(f"{what}: may be stored")
                for header in ("etag", "last-modified", "expires", "set-cookie"):
                    if header in answer.headers:
                        problems.append(f"{what}: has {header}")
                if answer.headers[REQUEST_ID] != answer.request.headers[REQUEST_ID]:
                    problems.append(f"{what}: answers another request")

    assert problems == []
    # Successes and every kind of refusal were among them.
    assert statuses == {200, 401, 403, 404, 405, 422}


async def test_every_route_of_the_table_was_looked_at_for_caching(world: World) -> None:
    # The routes outside /api/ carry no personal data in their answers;
    # everything under /api/v1 is covered by the default above.
    personal = {
        rule.path
        for rule in ROUTES
        if rule.kind.value in ("session", "repository", "admin")
    }

    assert {path for path in personal if not path.startswith("/api/")} == {
        "/auth/logout"
    }
    answer = await world.call("alice", "POST", "/auth/logout")
    assert answer.status_code == 403
    assert answer.headers["cache-control"] == "no-store"


# --- At the same time -----------------------------------------------------------------


def _expected(world: World, actor: str, path: str) -> tuple[int, object]:
    """Status and body the model expects for one GET."""
    signed_in = actor in PEOPLE
    if path == ME:
        return (200, PEOPLE[actor].login) if signed_in else (401, None)
    if path == REPOS_PATH:
        return (200, world.listing(actor)) if signed_in else (401, None)
    if path.startswith(ADMIN_REPOSITORIES):
        return (200, world.admin_listing()) if actor == "dana" else (404, None)
    repo = {world.repo_path(key): key for key in (*REPOS, MISSING)}[path]
    if not signed_in:
        return 401, None
    if repo in world.model.visible(actor):
        return 200, world.item(actor, repo)
    return 404, None


def _got(path: str, answer: httpx.Response) -> tuple[int, object]:
    if answer.status_code != 200:
        return answer.status_code, None
    body = answer.json()
    if path == ME:
        return 200, body["user"]["login"]
    if path == REPOS_PATH or path.startswith(ADMIN_REPOSITORIES):
        return 200, body["repositories"]
    return 200, body


async def test_requests_at_the_same_time_each_get_their_own_answer(
    committed_world: World,
) -> None:
    """300 requests of five actors, mixed by a seeded generator, twenty at
    a time on real, separate database connections."""
    world = committed_world
    paths = [
        ME,
        REPOS_PATH,
        ADMIN_REPOSITORIES,
        *(world.repo_path(repo) for repo in (*REPOS, MISSING)),
    ]
    rng = random.Random(20261225)  # noqa: S311 - a test sequence, not a secret
    jobs = [(rng.choice(ACTORS), rng.choice(paths)) for _ in range(300)]
    expected = {job: _expected(world, *job) for job in set(jobs)}

    problems: list[str] = []
    for start in range(0, len(jobs), 20):
        batch = jobs[start : start + 20]
        answers = await asyncio.gather(
            *(world.call(actor, "GET", path) for actor, path in batch)
        )
        for (actor, path), answer in zip(batch, answers, strict=True):
            if _got(path, answer) != expected[(actor, path)]:
                problems.append(f"{actor} GET {path}: {answer.status_code}")
            if answer.headers[REQUEST_ID] != answer.request.headers[REQUEST_ID]:
                problems.append(f"{actor} GET {path}: the answer of another request")
            as_admin = actor == "dana" and path.startswith(ADMIN_REPOSITORIES)
            problems += [
                f"{actor} GET {path}: shows {label}"
                for label in world.leaks(actor, answer, as_admin=as_admin)
            ]

    assert problems == []
    # Every actor asked every kind of address at least once.
    assert {actor for actor, _ in jobs} == set(ACTORS)
    assert {path for _, path in jobs} == set(paths)
    # And in the log no line of one request names the user of another.
    assert _misattributed(world) == []


async def test_one_users_access_changing_disturbs_nobody_else(
    committed_world: World,
) -> None:
    """bob's role on the shared repository changes six times, by real
    syncs that commit, while everybody keeps asking."""
    world = committed_world
    shared = world.repo_path("S")
    alices_list = world.listing("alice")
    alices_view = world.item("alice", "S")
    admin_list = world.admin_listing()
    seen: dict[str, list[Any]] = {"alice": [], "bob": [], "carol": [], "dana": []}
    problems: list[str] = []

    async def change() -> None:
        for round_ in range(6):
            world.say("bob", "acme", "S", "write" if round_ % 2 == 0 else "read")
            await world.sync("bob")

    async def ask(actor: str, times: int) -> None:
        for _ in range(times):
            listed = await world.call(actor, "GET", REPOS_PATH)
            one = await world.call(actor, "GET", shared)
            foreign = await world.call(actor, "GET", world.repo_path("A1"))
            seen[actor].append((listed, one, foreign))
            for answer in (listed, one, foreign):
                problems.extend(
                    f"{actor}: shows {label}" for label in world.leaks(actor, answer)
                )

    async def ask_as_admin(times: int) -> None:
        for _ in range(times):
            answer = await world.call("dana", "GET", ADMIN_REPOSITORIES)
            seen["dana"].append(answer)

    await asyncio.gather(
        change(), ask("alice", 25), ask("bob", 25), ask("carol", 15), ask_as_admin(15)
    )

    assert problems == []
    # alice: the same answers throughout. Her role never moved.
    for listed, one, foreign in seen["alice"]:
        assert listed.json()["repositories"] == alices_list
        assert one.json() == alices_view
        assert foreign.status_code == 200
    # bob: one of his two roles, never alice's; her repository never.
    roles = set()
    for listed, one, foreign in seen["bob"]:
        assert one.status_code == 200
        roles.add(one.json()["permission"])
        assert {item["id"] for item in listed.json()["repositories"]} == {
            world.repo_ids[key] for key in ("B1", "B2", "S")
        }
        assert foreign.status_code == 404
    assert roles <= {"read", "write"}
    # carol: nothing, throughout.
    for listed, one, foreign in seen["carol"]:
        assert listed.json()["repositories"] == []
        assert (one.status_code, foreign.status_code) == (404, 404)
        assert plain(one) == plain(foreign)
    for answer in seen["dana"]:
        assert answer.json()["repositories"] == admin_list
    assert _misattributed(world) == []
    assert await world.problems() == []


@pytest.mark.parametrize("victim", ["alice", "bob"])
async def test_a_revocation_in_the_middle_of_everybodys_requests(
    committed_world: World, victim: str
) -> None:
    """One person revokes the App while all five actors are asking. From
    the moment it is stored, that person gets 401 and nothing else; for
    everybody else every answer stays the same."""
    world = committed_world
    others = [person for person in PEOPLE if person != victim]
    lists = {person: world.listing(person) for person in others}
    answers: dict[str, list[httpx.Response]] = {actor: [] for actor in ACTORS}

    async def ask(actor: str, times: int) -> None:
        for _ in range(times):
            answers[actor].append(await world.call(actor, "GET", REPOS_PATH))

    async def revoke() -> None:
        await asyncio.sleep(0)
        await world.revoke(victim)

    await asyncio.gather(revoke(), *(ask(actor, 20) for actor in ACTORS))

    statuses = [answer.status_code for answer in answers[victim]]
    # Signed in, then signed out for good: no 200 after the first 401.
    assert statuses == sorted(statuses)
    assert set(statuses) <= {200, 401}
    assert statuses[-1] == 401
    for person in others:
        for answer in answers[person]:
            assert answer.status_code == 200
            assert answer.json()["repositories"] == lists[person]
    assert {answer.status_code for answer in answers[VISITOR]} == {401}
    assert await world.problems() == []
