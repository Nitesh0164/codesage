"""Which functions get a test (``app.testgen.targets``)."""

import warnings
from typing import Any

import pytest

from app.review.context import FileContext, build_context
from app.review.diff import ChangedFile, parse_file
from app.services.pull_reader import PreparedFile
from app.testgen.targets import (
    MAX_EXAMPLE_BYTES,
    MAX_IMPORT_BYTES,
    MAX_NAMES,
    MAX_SOURCE_BYTES,
    MAX_TARGETS,
    MAX_TEST_FILE_BYTES,
    MAX_TEST_FILES,
    StyleHints,
    Target,
    find_targets,
    module_name,
    parse_python,
    style_hints,
)

PLANTED = "ghp" + "_" + "aB3dE6gH9j" * 4


def _prepared(
    text: str, path: str = "src/app/a.py", *, added: set[int] | None = None
) -> PreparedFile:
    """A file in which the lines ``added`` are new. None: all of them."""
    lines = text.split("\n")[:-1]
    new = set(range(1, len(lines) + 1)) if added is None else added
    hunks = []
    before = 0
    for number, line in enumerate(lines, 1):
        if number in new:
            hunks.append(f"@@ -{number - 1 - before},0 +{number} @@\n+{line}")
            before += 1
    change = parse_file(path=path, status="modified", patch="\n".join(hunks))
    assert isinstance(change, ChangedFile)
    context = build_context(change, text, max_bytes=100_000)
    assert isinstance(context, FileContext)
    return PreparedFile(change, text, context)


def _one(text: str, **changes: Any) -> Target:
    (target,) = find_targets([_prepared(text, **changes)])
    return target


def _names(text: str, **changes: Any) -> list[str]:
    return [target.name for target in find_targets([_prepared(text, **changes)])]


# --- Which functions ------------------------------------------------------------------


def test_a_changed_function_comes_with_what_a_test_needs() -> None:
    text = (
        "import os\n"
        "from math import (\n"
        "    sqrt,\n"
        ")\n"
        "LIMIT = 3\n"
        "@cache\n"
        "def root(\n"
        "    x: int,\n"
        ") -> float:\n"
        "    # Why\n"
        "    return sqrt(x)\n"
        "def other() -> int:\n"
        "    return 1\n"
    )

    target = _one(text, added={10, 11})

    assert target == Target(
        path="src/app/a.py",
        module="app.a",
        name="root",
        is_async=False,
        # The comment does not count.
        changed_lines=1,
        signature="def root(\n    x: int,\n) -> float:\n    # Why",
        source="\n".join(text.split("\n")[5:11]),
        imports="import os\nfrom math import (\n    sqrt,\n)",
        importable=("root", "LIMIT", "other"),
    )


def test_only_what_is_public_and_can_be_reached() -> None:
    text = (
        "def _hidden():\n    return 1\n"
        "def outer():\n    def inner():\n        return 1\n    return inner\n"
        "class _Hidden:\n    def run(self):\n        return 1\n"
        "class Shop:\n"
        "    size = 1\n"
        "    def __init__(self):\n        self.x = 1\n"
        "    def _help(self):\n        return 1\n"
        "    async def buy(self):\n        return 1\n"
        "    class Inner:\n        def run(self):\n            return 1\n"
        "if True:\n    def late():\n        return 1\n"
        "def pr\u00efce():\n    return 1\n"
        f"def {'x' * 101}():\n    return 1\n"
    )

    found = find_targets([_prepared(text)])

    assert [(one.name, one.is_async) for one in found] == [
        ("outer", False),
        ("Shop.buy", True),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "...",
        "pass",
        '"""Only words."""',
        "raise NotImplementedError",
        'raise NotImplementedError("x")',
    ],
)
def test_without_code_there_is_nothing_to_test(body: str) -> None:
    assert _names(f"def f():\n    {body}\n") == []


@pytest.mark.parametrize("body", ["raise", "raise a.B()", "raise ValueError"])
def test_to_raise_is_code(body: str) -> None:
    assert _names(f"def f():\n    {body}\n") == ["f"]


def test_only_functions_with_new_code_count() -> None:
    text = (
        "@old\n"
        "def decorated():\n    return 1\n"
        'def words():\n    """Long\n    text."""\n    return 1\n'
        "def comment():\n    # text\n\n    return 1\n"
        "def same():\n    return 1\n"
        'def short(): "x"; return 1\n'
    )

    assert _names(text, added={1, 5, 6, 9, 10, 14}) == ["decorated", "short"]


def test_the_most_changed_come_first_and_not_too_many() -> None:
    small = "".join(f"def f{n}():\n    return {n}\n" for n in range(MAX_TARGETS))
    large = "def big():\n    a = 1\n    return a\n"

    found = find_targets(
        [_prepared(small, "src/app/b.py"), _prepared(large, "src/app/z.py")]
    )

    assert [one.name for one in found] == ["big", "f0", "f1", "f2", "f3"]


def test_of_two_with_the_same_name_the_last_one_counts() -> None:
    target = _one("def f():\n    return 1\ndef f():\n    return 2\n")
    assert target.source == "def f():\n    return 2"


def test_a_method_comes_with_its_class_and_how_it_is_made() -> None:
    text = (
        "@dataclass\n"
        "class Shop(Base):\n"
        '    """Sells."""\n'
        "    def __init__(self, x):\n"
        "        self.x = x\n"
        "    def a(self):\n"
        "        return 1\n"
        "    @property\n"
        "    def b(self):\n"
        "        return self.x\n"
    )

    target = _one(text, added={10})

    assert (target.name, target.importable) == ("Shop.b", ("Shop",))
    assert target.source == (
        "@dataclass\n"
        "class Shop(Base):\n\n"
        "    def __init__(self, x):\n"
        "        self.x = x\n\n"
        "    @property\n"
        "    def b(self):\n"
        "        return self.x"
    )


def test_a_class_whose_body_begins_with_a_decorator() -> None:
    target = _one("class A:\n    @x\n    def b(self):\n        return 1\n")
    assert target.source.startswith("class A:\n\n    @x\n    def b")


def test_a_function_on_one_line_has_a_signature() -> None:
    assert _one("def f(): return 1\n").signature == "def f(): return 1"


# --- What may be sent -----------------------------------------------------------------


def test_secrets_are_removed_from_all_of_it() -> None:
    text = (
        f"from x import y  # {PLANTED}\n"
        f'def f(key="{PLANTED}"):\n    return call("{PLANTED}")\n'
    )

    target = _one(text)

    shown = target.source + target.signature + target.imports
    assert PLANTED not in shown
    assert shown.count("[REDACTED:") == 4
    # And nothing of it in a log line by accident.
    assert "return" not in repr(target)


def test_a_function_that_is_too_long_is_left_out() -> None:
    long = "def f():\n" + "    call()\n" * (MAX_SOURCE_BYTES // 10)
    assert _names(long + "def g():\n    return 1\n") == ["g"]


def test_imports_are_cut_between_two_of_them() -> None:
    one = "from some_package import something\n"
    target = _one(one * 100 + "def f():\n    return 1\n")

    assert len(target.imports) <= MAX_IMPORT_BYTES
    assert set(target.imports.split("\n")) == {one.strip()}


def test_only_what_the_module_makes_itself_can_be_imported() -> None:
    text = (
        "import os\n"
        "run = os.system\n"
        "alias = os\n"
        "A = B = 1\n"
        "x.y = 2\n"
        "C: int = 3\n"
        "_D = 4\n"
        "class E: ...\n"
        "A = 5\n"
        "def f():\n    return 1\n"
    )
    assert _one(text).importable == ("f", "A", "B", "C", "E")


def test_the_list_of_names_has_an_end() -> None:
    text = "".join(f"N{n} = 1\n" for n in range(100)) + "def f():\n    return 1\n"

    names = _one(text).importable

    assert (len(names), names[0]) == (MAX_NAMES, "f")


# --- Files ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("src/app/a.py", "app.a"),
        ("backend/src/app/a.py", "app.a"),
        ("src/x/src/app/a.py", "app.a"),
        ("app/a.py", "app.a"),
        ("a.py", "a"),
        ("src/app/__init__.py", "app"),
        # Not a package, so the packages begin below it.
        ("my-service/app/a.py", "app.a"),
        ("app/my-file.py", None),
        ("app/class.py", None),
        ("src/my-app/x-y/a.py", "a"),
        ("src/__init__.py", None),
        ("app/a.pyi", None),
        ("app/a.txt", None),
        ("\u00e4pp/b\u00e4.py", None),
        # ``import json`` is another module.
        ("json.py", None),
        ("src/os/path.py", None),
        ("pytest/a.py", None),
        # Tests
        ("tests/helpers.py", None),
        ("app/tests/a.py", None),
        ("app/test_a.py", None),
        ("app/a_test.py", None),
        ("app/conftest.py", None),
        ("app/tests.py", None),
        ("app/latest.py", "app.latest"),
    ],
)
def test_the_name_of_the_module_comes_from_the_path(
    path: str, name: str | None
) -> None:
    assert module_name(path) == name


@pytest.mark.parametrize("path", ["tests/a.py", "app/__main__.py", "json.py"])
def test_a_file_that_cannot_be_imported_gives_nothing(path: str) -> None:
    assert _names("def f():\n    return 1\n", path=path) == []


@pytest.mark.parametrize(
    "text",
    [
        "def f(:\n",
        "def f():\n    return 1\x00\n",
        "def f():\n    return " + "(" * 5_000 + ")" * 5_000 + "\n",
        "def f():\n    return " + "-" * 50_000 + "1\n",
        # Python counts this as a line of its own, GitHub does not.
        "# a\rdef f():\n    return 1\n",
    ],
    ids=["syntax", "null", "brackets", "deep", "return"],
)
def test_a_file_that_does_not_parse_gives_nothing(text: str) -> None:
    assert parse_python(text) is None
    assert _names(text) == []


def test_windows_line_ends_change_nothing() -> None:
    target = _one("def f():\r\n    return 1\r\n")
    assert target.source == "def f():\n    return 1"


def test_a_warning_about_the_code_is_not_shown() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert parse_python("x = '\\d'\n") is not None


# --- How the repository tests ---------------------------------------------------------


def test_the_hints_are_our_sentences_and_one_example() -> None:
    hints = style_hints(
        {
            "tests/test_b.py": "def test_b(monkeypatch):\n    assert 2\n",
            "tests/test_a.py": (
                "import pytest\n"
                "class TestA:\n    pass\n"
                "@pytest.mark.parametrize('x', [1])\n"
                f"def test_a(x):\n    assert x != '{PLANTED}'\n"
            ),
        }
    )

    assert hints.facts == (
        "Tests are methods of classes named Test...",
        "Cases are listed with pytest.mark.parametrize.",
        "Things are replaced with the fixture monkeypatch.",
    )
    assert hints.example.startswith("@pytest.mark.parametrize('x', [1])\ndef test_a(x)")
    assert "[REDACTED:" in hints.example
    assert PLANTED not in hints.example
    assert "test_a" not in repr(hints)


def test_an_example_that_is_too_long_is_not_cut_but_left_out() -> None:
    long = f"def test_x():\n    assert '{'a b ' * MAX_EXAMPLE_BYTES}'\n"

    assert style_hints({"a.py": long}).example == ""
    short = "def test_y():\n    assert 1"
    assert style_hints({"a.py": f"{long}{short}\n"}).example == short


def test_files_that_cannot_be_used_are_passed_over() -> None:
    good = "def test_x():\n    assert 1\n"
    hints = style_hints(
        {
            "a.py": "def (",
            "b.py": "#" * (MAX_TEST_FILE_BYTES + 1),
            "secrets.py": good,
        }
    )
    assert hints == StyleHints()


def test_only_a_few_files_are_read() -> None:
    files = {f"a{n}.py": "x = 1\n" for n in range(MAX_TEST_FILES)}
    late = {"b.py": "def test_x(monkeypatch):\n    assert 1\n"}
    assert style_hints(files | late) == StyleHints()
