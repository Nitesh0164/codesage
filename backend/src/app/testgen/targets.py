"""For which functions tests are written, and what the model gets to see of them.

Only public functions and methods in which lines were added. What is private can change
at any time, and a test for it would only be in the way.

The text is read with ``ast`` and never run. The numbers of the lines come from there;
the lines themselves are taken from the version without secrets, as in ``context``.

A test has to import what it tests, so the name of the module is worked out from the
path. If that cannot work, there is no test: a folder whose name is no Python name, or
a file that is called like a module of Python itself (``import json`` would then mean
another one).
"""

import ast
import keyword
import re
import sys
import warnings
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from app.review.context import clean_rows, lines_of
from app.review.filters import is_secret_file
from app.review.redaction import redact
from app.services.pull_reader import PreparedFile

MAX_TARGETS = 5
# A longer function is left out. Half of one would only lead to wrong tests.
MAX_SOURCE_BYTES = 4_000
MAX_IMPORT_BYTES = 800
# What a test may import from the module. Names, not their code.
MAX_NAMES = 40
MAX_NAME_CHARS = 100

MAX_EXAMPLE_BYTES = 800
MAX_TEST_FILES = 5
MAX_TEST_FILE_BYTES = 100_000

_Function = ast.FunctionDef | ast.AsyncFunctionDef
# Names a test needs for itself. A module that is called like that would hide them.
_TAKEN = sys.stdlib_module_names | {"pytest", "_pytest", "conftest"}
_TEST_FILE = re.compile(r"(?:test_.*|.*_test|tests?|conftest)\.pyi?", re.IGNORECASE)
_TEST_FOLDERS = frozenset({"test", "tests", "testing"})


@dataclass(frozen=True)
class Target:
    path: str
    # As it is imported: ``app.services.prices``.
    module: str
    # ``function`` or ``Class.method``.
    name: str
    is_async: bool
    # The added lines in it, without comments and empty lines.
    changed_lines: int
    # All of these without secrets.
    signature: str = field(repr=False)
    source: str = field(repr=False)
    imports: str = field(repr=False)
    # Public names the module itself defines. The one to be tested comes first.
    importable: tuple[str, ...]


@dataclass(frozen=True)
class StyleHints:
    """How the repository writes its tests."""

    # Our own sentences.
    facts: tuple[str, ...] = ()
    # One test of the repository, without secrets. Data, like all its code.
    example: str = field(default="", repr=False)


def find_targets(files: Iterable[PreparedFile]) -> tuple[Target, ...]:
    """The functions with the most added lines first."""
    found: list[tuple[int, str, int, Target]] = []
    for file in files:
        for line, target in _targets_in(file):
            found.append((-target.changed_lines, target.path, line, target))
    found.sort(key=lambda one: one[:3])
    return tuple(one[3] for one in found[:MAX_TARGETS])


def style_hints(test_files: Mapping[str, str]) -> StyleHints:
    """From the text of test files of the repository, by path, NOT redacted."""
    trees: list[tuple[ast.Module, str]] = []
    for path in sorted(test_files):
        text = test_files[path]
        if is_secret_file(path) or len(text.encode("utf-8", "replace")) > (
            MAX_TEST_FILE_BYTES
        ):
            continue
        tree = parse_python(text)
        if tree is not None:
            trees.append((tree, text))
        if len(trees) == MAX_TEST_FILES:
            break
    return StyleHints(
        facts=_facts([tree for tree, _ in trees]), example=_example(trees)
    )


def parse_python(text: str) -> ast.Module | None:
    """None if it is no Python, or nested too deeply. Nothing is run."""
    if "\r" in text.replace("\r\n", "\n"):
        # For Python that ends a line, for everything else in here it does not.
        return None
    try:
        with warnings.catch_warnings():
            # A warning about the code would quote it.
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def module_name(path: str) -> str | None:
    """None if no test could import it."""
    parts = path.split("/")
    if not path.endswith(".py") or _is_test_file(parts):
        return None
    parts[-1] = parts[-1].removesuffix(".py")
    if "src" in parts[:-1]:
        # Usually not a package, but the folder in which the packages are.
        last = len(parts) - 1 - parts[::-1].index("src", 1)
        parts = parts[last + 1 :]
    if parts[-1] == "__init__":
        parts.pop()
    # A folder with such a name cannot be a package, so the packages begin below it.
    while len(parts) > 1 and not _is_name(parts[0]):
        parts.pop(0)
    if not parts or not all(_is_name(part) for part in parts) or parts[0] in _TAKEN:
        return None
    return ".".join(parts)


def _is_name(text: str) -> bool:
    return text.isascii() and text.isidentifier() and not keyword.iskeyword(text)


def _is_test_file(parts: Sequence[str]) -> bool:
    return bool(_TEST_FILE.fullmatch(parts[-1])) or any(
        part.lower() in _TEST_FOLDERS for part in parts[:-1]
    )


# --- One file -------------------------------------------------------------------------


def _targets_in(file: PreparedFile) -> Iterator[tuple[int, Target]]:
    module = module_name(file.change.path)
    if module is None or module.rpartition(".")[2] == "__main__":
        # To import that one would start the program.
        return
    tree = parse_python(file.text)
    if tree is None:
        return
    raw = lines_of(file.text)
    rows, _ = clean_rows(file.change, raw)
    clean = [row.text.rstrip("\r") for row in rows if row.number is not None]
    added = {
        number
        for number in file.change.added_lines
        if raw[number - 1].strip() and not raw[number - 1].lstrip().startswith("#")
    }
    names = _public_names(tree)
    imports = _imports(tree, clean)
    # By name: of two definitions of the same one, Python keeps the last.
    functions = {name: (node, owner) for name, node, owner in _public_functions(tree)}
    for name, (node, owner) in functions.items():
        first, last = _first_line(node), node.end_lineno or node.lineno
        changed = added.intersection(range(first, last + 1)) - _docstring(node)
        source = "\n".join(_source(clean, node, owner))
        if not changed or len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            continue
        root = name.partition(".")[0]
        yield (
            first,
            Target(
                path=file.change.path,
                module=module,
                name=name,
                is_async=isinstance(node, ast.AsyncFunctionDef),
                changed_lines=len(changed),
                signature="\n".join(clean[node.lineno - 1 : _header_end(node)]),
                source=source,
                imports=imports,
                importable=(root, *(one for one in names if one != root))[:MAX_NAMES],
            ),
        )


def _public_functions(
    tree: ast.Module,
) -> Iterator[tuple[str, _Function, ast.ClassDef | None]]:
    """On the first level, and in classes on the first level. Nothing deeper can be
    reached from a test."""
    for node in tree.body:
        if isinstance(node, _Function) and _is_testable(node):
            yield node.name, node, None
        elif isinstance(node, ast.ClassDef) and _is_public(node.name):
            for inner in node.body:
                if isinstance(inner, _Function) and _is_testable(inner):
                    yield f"{node.name}.{inner.name}", inner, node


def _is_public(name: str) -> bool:
    # Only plain letters: another one may look the same and be another name.
    return name.isascii() and not name.startswith("_") and len(name) <= MAX_NAME_CHARS


def _is_testable(node: _Function) -> bool:
    if not _is_public(node.name):
        return False
    # Nothing to test: `...`, `pass`, only a docstring, or "not implemented".
    return not all(_says_nothing(statement) for statement in node.body)


def _says_nothing(statement: ast.stmt) -> bool:
    if isinstance(statement, ast.Raise):
        error = statement.exc
        if isinstance(error, ast.Call):
            error = error.func
        return isinstance(error, ast.Name) and error.id == "NotImplementedError"
    return isinstance(statement, ast.Pass) or (
        isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
    )


def _first_line(node: _Function | ast.ClassDef) -> int:
    return min([node.lineno, *(one.lineno for one in node.decorator_list)])


def _header_end(node: _Function | ast.ClassDef) -> int:
    """The last line of ``def ...:``. What is between it and the body is a comment."""
    body = node.body[0]
    # A decorator belongs to the body as well.
    first = _first_line(body) if isinstance(body, _Scope) else body.lineno
    return max(node.lineno, first - 1)


_Scope = _Function | ast.ClassDef


def _docstring(node: _Function) -> set[int]:
    first = node.body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
        # `def f(): "text"` is all on one line, with the signature.
        and first.lineno > node.lineno
    ):
        return set(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return set()


def _source(
    clean: Sequence[str], node: _Function, owner: ast.ClassDef | None
) -> list[str]:
    """Of a method also how its class begins and how an object of it is made."""
    lines = clean[_first_line(node) - 1 : node.end_lineno]
    if owner is None:
        return [*lines]
    head = [*clean[_first_line(owner) - 1 : _header_end(owner)]]
    for inner in owner.body:
        if isinstance(inner, _Function) and inner.name == "__init__":
            head += ["", *clean[_first_line(inner) - 1 : inner.end_lineno]]
    return [*head, "", *lines]


def _imports(tree: ast.Module, clean: Sequence[str]) -> str:
    """Whole statements, as many as fit."""
    kept: list[str] = []
    room = MAX_IMPORT_BYTES
    for node in tree.body:
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        text = "\n".join(clean[node.lineno - 1 : node.end_lineno])
        room -= len(text.encode("utf-8")) + 1
        if room < 0:
            break
        kept.append(text)
    return "\n".join(kept)


def _public_names(tree: ast.Module) -> list[str]:
    """What the module makes itself. Not what it imports, and not another name for
    that (``run = subprocess.run``): a test gets nothing of it from here."""
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, _Scope):
            names.append(node.name)
        elif isinstance(node, ast.Assign | ast.AnnAssign) and not isinstance(
            node.value, ast.Name | ast.Attribute
        ):
            goals = node.targets if isinstance(node, ast.Assign) else [node.target]
            names += [goal.id for goal in goals if isinstance(goal, ast.Name)]
    # Also each only once, in this order.
    return [name for name in dict.fromkeys(names) if _is_public(name)]


# --- How the repository writes its tests ----------------------------------------------


def _facts(trees: Sequence[ast.Module]) -> tuple[str, ...]:
    words: set[str] = set()
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                words.add(node.id)
            elif isinstance(node, ast.Attribute):
                words.add(node.attr)
            elif isinstance(node, ast.arg):
                words.add(node.arg)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                words.add("class Test")
    facts = {
        "class Test": "Tests are methods of classes named Test...",
        "parametrize": "Cases are listed with pytest.mark.parametrize.",
        "monkeypatch": "Things are replaced with the fixture monkeypatch.",
        "patch": "Things are replaced with unittest.mock.patch.",
        "asyncio": "Async tests are marked with pytest.mark.asyncio.",
    }
    return tuple(fact for word, fact in facts.items() if word in words)


def _example(trees: Sequence[tuple[ast.Module, str]]) -> str:
    """The first short test that fits."""
    for tree, text in trees:
        # First without secrets, then cut: half a secret would not be found.
        clean = redact(text.replace("\r\n", "\n")).text.split("\n")
        for node in tree.body:
            if isinstance(node, _Function) and node.name.startswith("test"):
                example = "\n".join(clean[_first_line(node) - 1 : node.end_lineno])
                if len(example.encode("utf-8", "replace")) <= MAX_EXAMPLE_BYTES:
                    return example
    return ""
