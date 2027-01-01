"""The frontend says in its own words what the API refuses and what the audit log
records. It knows both by a fixed word, and both sides are read here as text: a new one
without a sentence is noticed, and a sentence for a word that is gone as well.
"""

import ast
import importlib
import re
from pathlib import Path

import pytest

from app.core.errors import ConflictError
from app.models import BudgetPeriodKind
from app.repositories.system_audit import BECAME_PUBLIC_ACTION
from app.services.login import LoginFailure

BACKEND = Path(__file__).resolve().parents[1]
SERVICES = BACKEND / "src" / "app" / "services"
FRONTEND = BACKEND.parent / "frontend" / "src"


def _keys(file: str, name: str) -> set[str]:
    """Of ``const <name> = new Map([['key', ...], ...])``."""
    source = (FRONTEND / file).read_text(encoding="utf-8")
    [body] = re.findall(
        rf"^const {name} = new Map\(\[\n(.*?)^\]\)", source, re.M | re.S
    )
    # The first text after the bracket, on the same line or on the next one.
    keys = re.findall(r"^ {2}\[\s*'([^']+)',", body, re.M)
    assert len(keys) == len(re.findall(r"^ {2}\[", body, re.M)), "a key was not read"
    assert len(keys) == len(set(keys))
    return set(keys)


def _conflicts(service: str) -> set[str]:
    """The code of every 409 that this service raises."""
    module = importlib.import_module(f"app.services.{service}")
    tree = ast.parse((SERVICES / f"{service}.py").read_text(encoding="utf-8"))
    raised = {
        node.exc.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
    }
    kinds = [getattr(module, name, None) for name in raised]
    return {
        kind.code
        for kind in kinds
        if isinstance(kind, type) and issubclass(kind, ConflictError)
    }


@pytest.mark.parametrize(
    ("service", "file"),
    [
        ("admin_actions", "components/admin/errors.tsx"),
        ("rerun", "components/RerunButton.tsx"),
    ],
)
def test_every_refusal_has_a_sentence(service: str, file: str) -> None:
    codes = _conflicts(service)
    assert len(codes) > 3
    assert _keys(file, "REFUSED") == codes


def test_every_way_a_sign_in_fails_has_a_sentence() -> None:
    assert _keys("pages/SignIn.tsx", "FAILURES") == {way.value for way in LoginFailure}


def test_every_recorded_change_has_a_name() -> None:
    source = (SERVICES / "admin_actions.py").read_text(encoding="utf-8")
    written = set(re.findall(r'"(admin\.[^"]+\.changed)"', source))
    # The one name that is put together.
    together = "admin.{kind.value}_limit.changed"
    assert {name for name in written if "{" in name} == {together}
    written.remove(together)
    for kind in (BudgetPeriodKind.DAY, BudgetPeriodKind.MONTH):
        written.add(together.replace("{kind.value}", kind.value))

    assert _keys("pages/admin/AuditLog.tsx", "CHANGES") == {
        *written,
        # What CodeSage does by itself.
        BECAME_PUBLIC_ACTION,
    }
