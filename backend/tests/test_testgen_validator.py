"""The first wall around a generated test (``app.testgen.validator``)."""

import builtins
import importlib
import tokenize
from typing import Any

import pytest

from app.testgen.validator import (
    _ALLOWED,
    MAX_CODE_BYTES,
    MAX_CODE_LINES,
    MAX_LINE_CHARS,
    Accepted,
    Reason,
    Rejected,
    validate,
)

HEAD = "from app.a import f\n"
TEST = "def test_x():\n    assert f(1) == 2\n"


def _check(code: str) -> Accepted | Rejected:
    return validate(code, module="app.a", importable=("f", "Shop", "LIMIT"), tested="f")


def _in_test(*lines: str, head: str = "") -> str:
    """A good test with these lines in it."""
    body = "".join(f"    {line}\n" for line in lines)
    return f"{HEAD}{head}def test_x():\n{body}    assert f(1) == 2\n"


def _reason(code: str) -> Reason | None:
    result = _check(code)
    return result.reason if isinstance(result, Rejected) else None


# --- What is accepted -----------------------------------------------------------------


def test_a_usual_test_file_is_accepted() -> None:
    code = '''\
"""Tests for f."""

from __future__ import annotations

import asyncio
import json
import math as m
from collections import abc
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, patch

import pytest

from app.a import LIMIT, Shop, f

pytestmark = pytest.mark.asyncio


class Fake:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, x):
        self.calls.append(x)
        return getattr(x, "name", type(x))


@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setattr("app.a.fetch", lambda: 1)
    monkeypatch.setattr(Shop, "size", 3)
    monkeypatch.delattr(Shop, "old", raising=False)
    monkeypatch.setenv("MODE", "x")
    return Shop()


@pytest.fixture()
def empty():
    yield []


@pytest.mark.parametrize("a, b", [(1, 2), pytest.param(2, 3, id="two")])
@pytest.mark.parametrize(("c", "d"), [(1, 2)])
def test_values(a, b, c, d, shop, empty):
    assert f(a) == b


class TestShop:
    def helper(self):
        return 1

    @patch("app.a.now", return_value=datetime(2026, 1, 1, tzinfo=UTC))
    @mock.patch.object(Shop, "__init__")
    def test_patched(self, made, now, capsys):
        with patch.dict("os.environ", {"A": "b"}), mock.patch("app.a.os.rm") as gone:
            f(1)
        gone.assert_called_once_with(1)

    def test_error(self):
        with pytest.raises(ValueError, match="x") as caught:
            f(None)
        assert caught.value.args == (m.pi, json.dumps({}))


async def test_waits():
    fake = AsyncMock()
    while True:
        if asyncio.run(f(fake)):
            break
    for _ in range(3):
        pass
    match f(1):
        case Shop(size=3) | {"a": 1, **rest}:
            pass
        case [*others] | others:
            pass
    fake.assert_awaited()
'''
    assert _check(code) == Accepted(
        ("test_values", "test_patched", "test_error", "test_waits")
    )


def test_every_allowed_name_exists() -> None:
    for module, names in _ALLOWED.items():
        found = importlib.import_module(module)
        assert [name for name in names if not hasattr(found, name)] == [], module


def test_no_allowed_name_is_a_module() -> None:
    """From a module one could go on to the next one."""
    for module, names in _ALLOWED.items():
        found = importlib.import_module(module)
        for name in names:
            assert type(getattr(found, name)).__name__ != "module", (module, name)


# --- Imports --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "import os",
        "import sys",
        "import subprocess as json",
        "import importlib.util",
        "import json, socket",
        "from os import path",
        "from builtins import open",
        "from ctypes import CDLL",
        "from io import open",
        "from json import codecs",
        "from json import *",
        "from app.a import *",
        "from app.a import os",
        "from app.a import _private",
        "from app.b import f",
        "from app import a",
        "import app.a",
        "import app.a as a",
        "import unittest.mock",
        "import unittest",
        "from . import a",
        "from .a import f",
        "from asyncio import sleep",
        "from asyncio import create_subprocess_exec",
        "from pathlib import Path",
        "from itertools import cycle",
        "from pytest import skip",
        "from pytest import importorskip",
        "from unittest.mock import builtins",
        "from antigravity import fly",
        "import requests",
        # Two things under one name.
        "import json as f",
    ],
)
def test_only_what_is_on_the_list_is_imported(line: str) -> None:
    assert _reason(f"{line}\n{HEAD}{TEST}") is Reason.IMPORT
    assert _reason(_in_test(line)) is Reason.IMPORT


@pytest.mark.parametrize(
    "line",
    [
        "json.codecs.open('x', 'w')",
        "json.decoder",
        "j = json",
        "f(json)",
        "json = 1",
        "del json",
        "mock.sys",
        "m = mock",
        "pytest.skip('x')",
        "pytest.exit('x')",
        "pytest.main(['-p', 'x'])",
        "pytest.config",
        "asyncio.sleep(9)",
        "asyncio.subprocess",
    ],
)
def test_a_module_is_only_used_for_its_allowed_names(line: str) -> None:
    head = "import asyncio\nimport json\nimport pytest\nfrom unittest import mock\n"
    assert _reason(_in_test(line, head=head)) in (Reason.IMPORT, Reason.FORBIDDEN_NAME)


# --- Names ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "open('x')",
        "eval('1')",
        "exec('1')",
        "compile('1', 'x', 'eval')",
        "input()",
        "breakpoint()",
        "globals()['x']",
        "vars(f)",
        "setattr(f, 'x', 1)",
        "e = eval",
        "getattr(f, name)",
        "getattr(f, '__glo' + 'bals__')",
        "getattr(f, '__globals__')",
        "getattr(f, 'os')",
        "getattr(f)",
        "getattr(*x)",
        "hasattr(f, name)",
        "g = getattr",
        "type('X', (), {'__match_args__': ('__globals__',)})",
        "type(*x, **y)",
        "list(map(getattr, [f], ['__globals__']))",
    ],
)
def test_dangerous_builtins_are_refused(line: str) -> None:
    assert _reason(_in_test(line)) is Reason.BUILTIN


@pytest.mark.parametrize(
    "line",
    [
        "__import__('os')",
        "__builtins__['open']",
        "__loader__",
        "f.__globals__['os']",
        "().__class__.__base__.__subclasses__()",
        "f._secret",
        "match f:\n        case object(__globals__=g):\n            pass",
        "match f:\n        case Shop(g):\n            pass",
    ],
)
def test_the_insides_are_private(line: str) -> None:
    assert _reason(_in_test(line)) is Reason.PRIVATE_ACCESS


@pytest.mark.parametrize("name", ["__del__", "__getattr__", "__reduce__"])
def test_only_harmless_special_methods_are_written(name: str) -> None:
    code = f"{HEAD}class A:\n    def {name}(self):\n        pass\n{TEST}"
    assert _check(code) == Rejected(Reason.PRIVATE_ACCESS, 3)


@pytest.mark.parametrize(
    "line",
    [
        "f.os.system('x')",
        "x.sys",
        "x.subprocess",
        "x.socket",
        "x.write_text('a')",
        "x.write_bytes(b'a')",
        "x.open()",
        "x.unlink()",
        "x.urlopen('a')",
        "x.sleep(100)",
        "x.tb",
        "x.traceback[0].frame",
        "x.f_globals",
        "x.gi_frame",
        "x.co_code",
        "capsys.request.config",
        "monkeypatch.chdir('/')",
        "monkeypatch.syspath_prepend('/')",
        "match f:\n        case object(os=g):\n            pass",
    ],
)
def test_names_that_never_belong_into_a_test(line: str) -> None:
    assert _reason(_in_test(line)) is Reason.FORBIDDEN_NAME


def test_the_fields_of_a_namedtuple_have_an_underscore() -> None:
    assert isinstance(_check(_in_test("x._asdict()", "x._replace(a=1)")), Accepted)


# --- To replace something -------------------------------------------------------------

_PATCH = "from unittest import mock\nfrom unittest.mock import patch\n"


@pytest.mark.parametrize(
    "line",
    [
        # Each string here is imported.
        "with patch('os.system'): pass",
        "with patch('antigravity.x'): pass",
        "with patch('app.ab.x'): pass",
        "with patch('app.a'): pass",
        "with patch(name): pass",
        "with patch(target='os.system'): pass",
        "with patch(*names): pass",
        "with mock.patch('os.system'): pass",
        "with patch.multiple('os', system=1): pass",
        "with patch.dict('sys.modules', {}): pass",
        "with patch('os.environ'): pass",
        # This would give all that the module has imported.
        "with patch.dict('app.a.__dict__') as d: pass",
        "with patch.stopall(): pass",
        # Whoever has the patcher has the module.
        "p = patch('app.a.os.system')",
        "patch('app.a.os').getter()",
        "patch('app.a.x').start()",
        "p = patch",
        "p = patch.object",
        "p = mock.patch",
        "monkeypatch.setattr('os.system', print)",
        "monkeypatch.setattr('app.ab.x', 1)",
        "monkeypatch.setattr(name, 1)",
        "monkeypatch.setattr(*names)",
        "monkeypatch.setattr()",
        "monkeypatch.delattr('os.remove')",
        "s = monkeypatch.setattr",
    ],
)
def test_only_the_module_under_test_is_patched(line: str) -> None:
    assert _reason(_in_test(line, head=_PATCH)) is Reason.PATCH


def test_a_patch_on_a_class_is_a_decorator_too() -> None:
    code = f"{HEAD}{_PATCH}@patch('app.a.x')\nclass TestA:\n    def test_x(self, x):\n"
    # Who gets the mock is only looked for at the function itself.
    assert _reason(f"{code}        assert f(x)\n") is Reason.FIXTURE
    assert _reason(f"{code}        assert f(x)\n".replace("self, x", "self")) is None


# --- pytest ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    ["tmp_path", "request", "pytester", "db", "monkeypatch, other", "*, db", "db, /"],
)
def test_only_known_fixtures_are_used(arguments: str) -> None:
    code = f"{HEAD}def test_x({arguments}):\n    assert f(1)\n"
    assert _check(code) == Rejected(Reason.FIXTURE, 2)
    fixture = f"import pytest\n@pytest.fixture\ndef own({arguments}):\n    return 1\n"
    assert _reason(f"{fixture}{HEAD}{TEST}") is Reason.FIXTURE


def test_a_mock_cannot_be_used_to_get_a_powerful_fixture() -> None:
    code = f"{HEAD}{_PATCH}@patch('app.a.x', new=1)\ndef test_x(request):\n"
    assert _reason(f"{code}    assert f(1)\n") is Reason.FIXTURE


@pytest.mark.parametrize(
    "decorator",
    [
        "pytest.mark.parametrize()",
        "pytest.mark.parametrize(names, [1])",
        "other",
        "a()",
    ],
)
def test_arguments_from_nowhere_are_refused(decorator: str) -> None:
    code = f"import pytest\n{HEAD}@{decorator}\ndef test_x(a):\n    assert f(a)\n"
    assert _reason(code) is Reason.FIXTURE


@pytest.mark.parametrize(
    "use",
    [
        "@pytest.mark.skip",
        "@pytest.mark.skipif(True, reason='x')",
        "@pytest.mark.xfail",
        "@pytest.mark.usefixtures('db')",
        "m = pytest.mark\n",
        "x = pytest.param(1, marks=pytest.mark.xfail)\n",
    ],
)
def test_a_skipped_test_is_none(use: str) -> None:
    assert _reason(f"import pytest\n{HEAD}{use}\n{TEST}") in (
        Reason.MARK,
        Reason.FORBIDDEN_NAME,
    )
    short = use.replace("pytest.mark", "mark").replace("pytest.param", "print")
    assert _reason(f"from pytest import mark\n{HEAD}{short}\n{TEST}") in (
        Reason.MARK,
        Reason.FORBIDDEN_NAME,
    )


@pytest.mark.parametrize(
    "code",
    [
        "pytest_plugins = ['x']\n",
        "collect_ignore = ['x']\n",
        "a, pytest_plugins = 1, ['x']\n",
        "def pytest_configure(config):\n    pass\n",
        "class pytest_x:\n    pass\n",
        "from app.a import LIMIT as pytest_plugins\n",
        "from app.a import LIMIT as __path__\n",
        "try:\n    f(1)\nexcept ValueError as pytest_plugins:\n    pass\n",
        "match f:\n    case pytest_plugins:\n        pass\n",
        "match f:\n    case [*pytest_plugins]:\n        pass\n",
        "match f:\n    case {**pytest_plugins}:\n        pass\n",
    ],
)
def test_a_test_does_not_change_pytest(code: str) -> None:
    assert _reason(f"{HEAD}{code}{TEST}") is Reason.PYTEST_HOOK


# --- Is it a test? --------------------------------------------------------------------


@pytest.mark.parametrize(
    "loop",
    [
        "while True:\n        pass",
        "while 1:\n        f(1)",
        "while True:\n        for x in y:\n            break",
        "while True:\n        while x:\n            break",
        "while True:\n        def g():\n            return 1",
        "while True:\n        g = lambda: 1",
    ],
)
def test_a_loop_without_an_end_is_refused(loop: str) -> None:
    assert _check(_in_test(loop)) == Rejected(Reason.ENDLESS_LOOP, 3)


@pytest.mark.parametrize(
    "loop",
    [
        "while x:\n        pass",
        "while False:\n        pass",
        "while True:\n        if x:\n            break",
        "while True:\n        return",
        "while True:\n        raise ValueError",
        "while True:\n        for x in y:\n            return",
        "while True:\n        for x in y:\n            pass\n"
        "        else:\n            break",
    ],
)
def test_a_loop_with_an_end_is_none_of_our_business(loop: str) -> None:
    assert _reason(_in_test(loop)) is None


@pytest.mark.parametrize(
    "code",
    [
        "",
        "def helper():\n    assert f(1)\n",
        "class Shop2:\n    def test_x(self):\n        assert f(1)\n",
        "def outer():\n    def test_x():\n        assert f(1)\n",
    ],
)
def test_without_a_test_there_is_nothing(code: str) -> None:
    assert _check(HEAD + code) == Rejected(Reason.NO_TEST, None)


@pytest.mark.parametrize(
    "line",
    [
        "f(1)",
        "assert True",
        "assert (f(1) == 3, 'always true')",
        "x.check()",
        "print()",
    ],
)
def test_each_test_has_to_be_able_to_fail(line: str) -> None:
    code = f"{HEAD}{TEST}def test_y():\n    {line}\n"
    assert _check(code) == Rejected(Reason.NO_ASSERTION, 4)


def test_it_has_to_be_about_the_target() -> None:
    assert _check(TEST) == Rejected(Reason.OTHER_TARGET, None)
    other = f"from app.a import Shop\n{TEST}"
    assert _check(other) == Rejected(Reason.OTHER_TARGET, None)
    renamed = "from app.a import f as g\ndef test_x():\n    assert g(1)\n"
    assert isinstance(_check(renamed), Accepted)


# --- The text -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "char",
    ["\u202e", "\u2066", "\u200b", "\u00ad", "\ufeff", "\x00", "\x0c", "\r", "\x1b"]
    + ["\u2028", "\u3164", "\ufe0f", "\U000e0041", "\ud800"],
    ids=ascii,
)
def test_what_cannot_be_seen_is_refused(char: str) -> None:
    assert _check(f"{HEAD}{TEST}# a{char}b\n") == Rejected(Reason.HIDDEN_TEXT, 4)


def test_a_letter_that_looks_like_another_one_is_refused() -> None:
    # Python reads it as "open".
    assert _check(_in_test("\uff4fpen('x')")) == Rejected(Reason.HIDDEN_TEXT, 3)
    assert isinstance(_check(_in_test("x = '\u00e4 \u4e2d'")), Accepted)


@pytest.mark.parametrize("line", ["# -*- coding: utf-7 -*-", "# vim: fileencoding=x"])
def test_the_file_is_read_as_it_was_checked(line: str) -> None:
    assert _check(f"{line}\n{HEAD}{TEST}") == Rejected(Reason.HIDDEN_TEXT, 1)
    assert _check(f"\n{line}\n{HEAD}{TEST}") == Rejected(Reason.HIDDEN_TEXT, 2)
    # Further down it means nothing.
    assert isinstance(_check(f"\n\n{line}\n{HEAD}{TEST}"), Accepted)


def test_a_mark_of_ours_is_no_value() -> None:
    code = _in_test("f('[REDACTED:github_token]')")
    assert _check(code) == Rejected(Reason.REDACTED, 3)


@pytest.mark.parametrize(
    ("code", "line"),
    [
        ("# x\n" * (MAX_CODE_BYTES // 4 + 1), None),
        ("\n" * MAX_CODE_LINES, None),
        ("x = 1" + " " * MAX_LINE_CHARS + "; y = 2\n", 1),
    ],
    ids=["bytes", "lines", "line"],
)
def test_too_much_is_not_looked_at(code: str, line: int | None) -> None:
    assert _check(code) == Rejected(Reason.TOO_LARGE, line)


@pytest.mark.parametrize("code", ["def (", "```python\nx\n```", "x = 1\\\n"])
def test_what_is_no_python_is_refused(code: str) -> None:
    assert _check(code) == Rejected(Reason.NOT_PYTHON, None)


def test_if_two_readers_do_not_agree_it_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(_: Any) -> Any:
        raise tokenize.TokenError("x")

    monkeypatch.setattr(tokenize, "generate_tokens", fails)
    assert _check(HEAD + TEST) == Rejected(Reason.NOT_PYTHON, None)


def test_a_long_chain_does_not_stop_the_check() -> None:
    lines = [f"x = x{'.a' * 90}" for _ in range(30)]
    assert isinstance(_check(_in_test(*lines)), Accepted)
    deep = "x = (\n" + "x\n.a" + "\n.a" * 250 + ")\n"
    assert isinstance(_check(f"{HEAD}{deep}{TEST}"), Accepted)


def test_the_first_problem_is_named_and_nothing_of_the_code() -> None:
    result = _check(_in_test("eval('hidden')", "import os"))

    assert result == Rejected(Reason.BUILTIN, 3)
    assert "hidden" not in repr(result)


def test_nothing_is_run(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("exec", "eval", "compile"):
        real = getattr(builtins, name)

        def only_to_read(
            *args: Any, real: Any = real, name: str = name, **more: Any
        ) -> Any:
            # ast.parse is a compile with this flag, which only gives the tree.
            assert name == "compile"
            assert args[3] & 0x400
            return real(*args, **more)

        monkeypatch.setattr(f"builtins.{name}", only_to_read)
    result = _check(HEAD + TEST)
    monkeypatch.undo()

    assert isinstance(result, Accepted)
