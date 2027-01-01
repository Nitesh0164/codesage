"""The isolation suite's own foundations: the route table is complete, the
names it searches for are unambiguous, the model follows its rules, and
nothing in the suite depends on the time of day or on chance.

No database is needed for any test in this file.
"""

import ast
from collections.abc import Callable
from itertools import combinations
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI

from app.api.routes import admin as admin_routes
from app.auth.permissions import Permission
from app.core.config import Settings
from app.main import create_app
from app.services import admin as admin_service
from support.access import MAX_AGE
from support.accounts import MovingClock
from support.budget import BUDGET_TABLES
from support.database import APP_TABLES
from support.isolation import (
    ADMIN,
    PEOPLE,
    REPOS,
    REVIEWS_PER_ACCOUNT,
    ROUTES,
    TENANT_TABLES,
    TENANTS,
    WALK_SEEDS,
    WALK_STEPS,
    Kind,
    Model,
    apply_to_model,
    orphaned,
    planned_walk,
    possible_events,
    served_routes,
    unclassified,
)
from support.keys import DUMMY_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

TESTS = Path(__file__).resolve().parent
SUITE = sorted([TESTS / "support" / "isolation.py", *TESTS.glob("test_isolation_*.py")])

# --- The route table ----------------------------------------------------------


def test_every_route_the_app_serves_has_a_rule(app: FastAPI) -> None:
    # A route that is not in the table has not been thought about. Add a
    # line to ROUTES in tests/support/isolation.py and say who may call it.
    assert unclassified(app) == set()


def test_every_rule_belongs_to_a_route_the_app_serves(app: FastAPI) -> None:
    assert orphaned(app) == set()


def test_no_rule_is_written_twice() -> None:
    keys = [(rule.method, rule.path) for rule in ROUTES]

    assert len(keys) == len(set(keys))


def test_production_serves_nothing_the_table_does_not_know(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
        )
    )

    assert unclassified(app) == set()
    # Only the API description and its pages are missing there.
    assert {path for _, path in orphaned(app)} == {
        "/api/openapi.json",
        "/api/docs",
        "/docs/oauth2-redirect",
    }


def test_a_new_route_without_a_rule_is_noticed(app: FastAPI) -> None:
    router = APIRouter(prefix="/repos")

    @router.get("/{repo_id}/findings")
    async def findings(repo_id: int) -> dict[str, int]:
        return {"id": repo_id}

    @router.delete("/{repo_id}/findings", include_in_schema=False)
    async def hidden(repo_id: int) -> None:
        return None

    app.include_router(router, prefix="/api/v1")

    @app.post("/somewhere-else")
    async def elsewhere() -> None:
        return None

    assert unclassified(app) == {
        ("GET", "/api/v1/repos/{repo_id}/findings"),
        # Hiding a route from the API description does not hide it here.
        ("DELETE", "/api/v1/repos/{repo_id}/findings"),
        ("POST", "/somewhere-else"),
    }


def test_the_hidden_admin_route_is_seen_with_all_its_methods(app: FastAPI) -> None:
    hidden = {m for m, path in served_routes(app) if path == f"{ADMIN}/{{rest:path}}"}

    assert hidden == {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def test_every_kind_of_route_is_used_and_has_its_test() -> None:
    # A new kind of route (say, one about a single review) needs a test of
    # its own in the matrix; a rule alone would only put it on a list.
    assert {rule.kind for rule in ROUTES} == set(Kind)
    matrix = (TESTS / "test_isolation_matrix.py").read_text(encoding="utf-8")
    for kind in Kind:
        assert f"_rules(Kind.{kind.name})" in matrix, kind


def test_the_audit_log_accepts_every_method_the_admin_router_answers() -> None:
    # Found by this suite: the router answered HEAD and OPTIONS, the audit
    # record refused them, and an administrator got 503 where everybody
    # else got 404. The two lists must be the same list.
    answered: set[str] = set()
    for route in admin_routes.router.routes:
        answered |= set(getattr(route, "methods", None) or ())

    assert answered == admin_service._METHODS


def test_a_route_about_one_repository_says_which_permission_it_needs() -> None:
    for rule in ROUTES:
        about_a_repository = "{repo_id}" in rule.path
        assert (rule.kind is Kind.REPOSITORY) == about_a_repository, rule.label
        assert (rule.min_permission is not None) == about_a_repository, rule.label
        if rule.min_permission is not None:
            assert type(rule.min_permission) is Permission


def test_everything_under_admin_is_an_admin_rule_and_nothing_else_is() -> None:
    for rule in ROUTES:
        assert (rule.kind is Kind.ADMIN) == rule.path.startswith(ADMIN), rule.label


def test_a_route_that_changes_something_is_never_public() -> None:
    changing = {rule.label: rule.kind for rule in ROUTES if rule.changes}

    assert Kind.PUBLIC not in changing.values()
    assert Kind.SIGN_IN not in changing.values()


# --- The names the suite searches for --------------------------------------------


def _names() -> dict[str, str]:
    names: dict[str, str] = {}
    for key, person in PEOPLE.items():
        names |= {
            f"{key} login": person.login,
            f"{key} name": person.name,
            f"{key} id": str(person.github_user_id),
        }
    for key, repo in REPOS.items():
        names |= {f"{key} name": repo.name, f"{key} id": str(repo.github_id)}
    for key, tenant in TENANTS.items():
        names |= {
            f"{key} account": tenant.account_login,
            f"{key} account id": str(tenant.account_id),
            f"{key} installation id": str(tenant.installation_id),
        }
    return names


def test_no_name_is_part_of_another() -> None:
    # Otherwise finding one could be mistaken for finding the other.
    names = _names()

    assert len(set(names.values())) == len(names)
    for (label, one), (other_label, other) in combinations(names.items(), 2):
        assert one not in other, (label, other_label)
        assert other not in one, (label, other_label)


def test_a_github_id_is_never_one_of_our_own_small_ids() -> None:
    # Our ids start at 1. An id from GitHub must not be mistaken for one.
    for label, value in _names().items():
        if label.endswith("id"):
            assert int(value) > 100_000, label


# --- The model -------------------------------------------------------------------


@pytest.fixture
def model() -> Model:
    model = Model(MovingClock())
    for person in PEOPLE:
        model.sign_in(person)
        model.sync(person)
    return model


def test_model_the_start(model: Model) -> None:
    assert model.visible("alice") == {"A1": "admin", "A2": "write", "S": "admin"}
    assert model.visible("bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert model.visible("carol") == {}
    assert model.visible("dana") == {}
    assert model.visible("visitor") == {}


def test_model_github_changes_nothing_until_a_sync(model: Model) -> None:
    model.say("bob", "acme", "S", "admin")
    assert model.visible("bob")["S"] == "read"

    model.sync("bob")
    assert model.visible("bob")["S"] == "admin"
    # Nobody else's role moved.
    assert model.visible("alice")["S"] == "admin"


def test_model_access_gets_too_old(model: Model) -> None:
    model.clock.advance(minutes=30)
    model.sync("bob")
    model.clock.advance(minutes=MAX_AGE.total_seconds() / 60 - 30)

    # Exactly the maximum age: no longer fresh.
    assert model.visible("alice") == {}
    assert not model.fresh("alice")
    assert model.visible("bob") != {}


def test_model_a_suspension_takes_everything_and_ending_it_gives_nothing_back(
    model: Model,
) -> None:
    model.suspend("acme")
    assert model.visible("alice") == {}
    assert model.visible("bob") == {"B1": "admin", "B2": "read"}

    model.unsuspend("acme")
    assert model.visible("alice") == {}

    model.sync("alice")
    assert model.visible("alice") == {"A1": "admin", "A2": "write", "S": "admin"}


def test_model_an_uninstall_is_final(model: Model) -> None:
    model.uninstall("globex")
    model.unsuspend("globex")
    model.add("B1", "globex")
    model.sync("bob")

    assert model.visible("bob") == {"S": "read"}
    assert model.removed == {"B1", "B2"}


def test_model_only_the_owner_can_remove_a_repository(model: Model) -> None:
    model.remove("A1", "globex")
    assert "A1" in model.visible("alice")

    model.remove("A1", "acme")
    assert "A1" not in model.visible("alice")


def test_model_a_moved_repository_needs_a_new_answer_from_github(model: Model) -> None:
    model.remove("A1", "acme")
    model.add("A1", "globex")
    model.sync("alice")
    # GitHub still lists it for her under ACME, where it no longer is.
    assert "A1" not in model.visible("alice")

    model.say("bob", "globex", "A1", "write")
    model.sync("bob")
    assert model.visible("bob")["A1"] == "write"
    # Spelled out here, not asked of the model: the other account's name.
    globex, atlas = TENANTS["globex"].account_login, REPOS["A1"].name
    assert model.full_name("A1") == f"{globex}/{atlas}"
    assert (globex[:6], atlas[:5]) == ("globex", "atlas")


def test_model_a_revocation_ends_everything_of_one_person(model: Model) -> None:
    model.revoke("alice")

    assert model.visible("alice") == {}
    assert not model.signed_in["alice"]
    assert not model.has_tokens["alice"]
    assert model.visible("bob") == {"B1": "admin", "B2": "read", "S": "read"}
    assert model.signed_in["bob"]


def test_model_a_run_belongs_to_the_owner_of_its_day(model: Model) -> None:
    assert model.pull_request("one", "A1", "acme") == "skipped_no_consent"
    # Not theirs: refused, and nothing is filed.
    assert model.pull_request("two", "A1", "globex") == "skipped_no_consent"
    assert model.visible_runs("alice", "A1") == ["one"]
    assert model.visible_runs("bob", "A1") is None

    model.remove("A1", "acme")
    model.add("A1", "globex")
    model.say("bob", "globex", "A1", "read")
    model.sync("bob")
    model.pull_request("three", "A1", "globex")

    assert model.visible_runs("bob", "A1") == ["three"]
    assert model.visible_runs("alice", "A1") is None


def test_model_a_consent_counts_for_later_events_only(model: Model) -> None:
    model.consents["A1"] = ("alice", model.clock.now)
    assert model.pull_request("same moment", "A1", "acme") == "skipped_no_consent"
    model.clock.advance(seconds=1)
    assert model.pull_request("later", "A1", "acme") == "skipped_reviews_off"
    model.reviews.add("A1")
    assert model.pull_request("switched on", "A1", "acme") == "queued"
    assert [run.delivery_id for run in model.runs] == [
        "same moment",
        "later",
        "switched on",
    ]


@pytest.mark.parametrize("tenant", ["acme", "globex"])
@pytest.mark.parametrize("event", ["add", "remove"])
def test_model_news_of_a_repository_ends_what_was_agreed_about_it(
    model: Model, event: str, tenant: str
) -> None:
    for repo, giver in (("A1", "alice"), ("S", "alice")):
        model.consents[repo] = (giver, model.clock.now)
        model.reviews.add(repo)

    getattr(model, event)("A1", tenant)

    assert set(model.consents) == model.reviews == {"S"}


def test_model_an_account_has_its_own_number_of_reviews(model: Model) -> None:
    for repo, giver in (("A1", "alice"), ("S", "alice"), ("B1", "bob")):
        model.consents[repo] = (giver, model.clock.now)
        model.reviews.add(repo)
    model.clock.advance(seconds=1)
    for number in range(REVIEWS_PER_ACCOUNT):
        assert model.pull_request(f"n{number}", "A1", "acme") == "queued"

    # Used up for every repository of the account, for nobody else.
    assert model.pull_request("A1 again", "A1", "acme") == "quota_blocked"
    assert model.pull_request("S", "S", "acme") == "quota_blocked"
    assert model.pull_request("B1", "B1", "globex") == "queued"
    # Shown as what they are, blocked ones too.
    assert (model.visible_runs("alice", "A1") or [])[0] == "A1 again"
    # A blocked one uses nothing up.
    assert model.reviews_used("acme") == REVIEWS_PER_ACCOUNT


def test_model_only_a_signed_in_administrator_can_agree(model: Model) -> None:
    assert model.who_could_agree() == [("alice", "A1"), ("alice", "S"), ("bob", "B1")]
    # GitHub says no, whatever the stored row says.
    model.say("alice", "acme", "A1", "write")
    model.sign_out("bob")
    assert model.who_could_agree() == [("alice", "S")]
    model.consents["S"] = ("alice", model.clock.now)
    model.reviews.add("S")
    assert model.who_could_agree() == []


def test_every_table_is_one_of_this_suite_or_belongs_to_nobody() -> None:
    # A new table has to be put on one of the two sides, on purpose.
    nobodys = {"webhook_deliveries", "audit_log", "consent_text_activations"}
    # Money and switches: only the system reads them, no user's request does.
    # Budgets and quotas belong to a GitHub account, not to a user of ours.
    nobodys |= BUDGET_TABLES
    # Hashes for the worker. No route reads them; the day one does, it moves over.
    nobodys |= {"pull_requests"}

    assert set(TENANT_TABLES) | nobodys == set(APP_TABLES)
    assert not set(TENANT_TABLES) & nobodys


# --- Deterministic ---------------------------------------------------------------


@pytest.mark.parametrize("seed", WALK_SEEDS)
def test_the_same_seed_is_the_same_walk(seed: int) -> None:
    first = planned_walk(seed)

    assert first == planned_walk(seed)
    assert len(first) == WALK_STEPS


def test_the_seeds_are_fixed_and_the_walks_differ() -> None:
    assert len(WALK_SEEDS) == 10
    assert list(WALK_SEEDS) == list(range(10))
    walks = {tuple(planned_walk(seed)) for seed in WALK_SEEDS}

    assert len(walks) == len(WALK_SEEDS)


def test_the_walks_together_use_every_kind_of_event() -> None:
    used = {event[0] for seed in WALK_SEEDS for event in planned_walk(seed)}

    assert used == {
        "sync",
        "say",
        "suspend",
        "unsuspend",
        "uninstall",
        "add",
        "remove",
        "wait",
        "revoke",
        "sign_in",
        "sign_out",
    }


def _runs_of_a_walk(seed: int) -> Model:
    """The walk of ``test_isolation_lifecycle``, in the model alone."""
    model = Model(MovingClock())
    for person in PEOPLE:
        model.sign_in(person)
        model.sync(person)
    for event in planned_walk(seed):
        apply_to_model(model, event)
        for person, repo in model.who_could_agree():
            assert model.change_consent(person, repo, give=True) == 200
            assert model.switch_reviews(person, repo, on=True) == 200
        model.clock.advance(seconds=1)
        for tenant in TENANTS:
            for repo in REPOS:
                model.pull_request(f"d-{len(model.runs)}", repo, tenant)
    return model


def test_the_walks_contain_real_reviews_and_used_up_quotas() -> None:
    # Otherwise they would say nothing about whom a review is shown to.
    walks = [_runs_of_a_walk(seed) for seed in WALK_SEEDS]

    for walk in walks:
        assert "queued" in {run.status for run in walk.runs}
    blocked = [w for w in walks if "quota_blocked" in {r.status for r in w.runs}]
    assert len(blocked) >= 5
    # Reviews of a former owner, that the present one must not be shown.
    assert any(
        run.status == "queued" and run.tenant != walk.home[run.repo]
        for walk in walks
        for run in walk.runs
    )


def test_the_possible_events_come_in_one_fixed_order() -> None:
    def fresh() -> Model:
        return Model(MovingClock())

    assert possible_events(fresh()) == possible_events(fresh())


_CLOCK_MODULES = {"time", "uuid", "secrets"}
_NOW_CALLS = {"now", "utcnow", "today"}


@pytest.mark.parametrize("path", SUITE, ids=lambda path: path.name)
def test_the_suite_asks_neither_the_clock_nor_chance(path: Path) -> None:
    """Every time is the test's own clock; every random choice has a seed.

    The same run, on any machine and on any day, makes the same requests
    in the same order and expects the same answers.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = {alias.name.split(".")[0] for alias in node.names}
            problems += [f"import {name}" for name in modules & _CLOCK_MODULES]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[0] in _CLOCK_MODULES or module == "app.core.clock":
                problems.append(f"from {module} import ...")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "random" and node.attr != "Random":
                problems.append(f"random.{node.attr}: use a seeded random.Random")
            if node.value.id in {"datetime", "date"} and node.attr in _NOW_CALLS:
                problems.append(f"{node.value.id}.{node.attr}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            unseeded = (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "random"
                and node.func.attr == "Random"
                and not node.args
            )
            if unseeded:
                problems.append("random.Random() without a seed")

    assert problems == []
