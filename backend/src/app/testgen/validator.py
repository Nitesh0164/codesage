"""Whether a generated test may be kept at all.

**This is the first wall and not the real one.** The real one is the sandbox (Phase 9):
no network, no secrets, no rights, and an end to time and memory. Here only the text is
looked at. It is never imported, compiled or run.

It is there for what goes wrong every day, and to make an attack harder: the model has
read the code of a stranger, who may have told it what to write. So imports are a list
of what is allowed, name by name. A module that is harmless itself leads to others
(``json.codecs.open`` is ``open``), so a module is only ever used as ``module.name``.

What it cannot see:

- what the function under test does. To call ``delete_all("/")`` looks like every other
  call, and the module under test is run when it is imported;
- a name of the module under test that stands for something dangerous
  (``RUN = partial(os.system)``);
- a loop that only never ends when it runs (``while x < 1``), and what needs too much
  memory (``"x" * 10**10``);
- what a method does on an object whose type is not known. Only names that never belong
  into a test are refused there;
- what a text becomes: ``"{0.__globals__}".format(f)`` shows what is in the module, as
  text only. And with enough effort a name can be put together when it runs:
  ``type(int)("X", ...)`` makes a class out of texts;
- whether the test is any good. ``assert f(1) == f(1)`` passes here.
"""

import ast
import builtins
import io
import re
import tokenize
import unicodedata
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from enum import StrEnum

from app.testgen.targets import parse_python

MAX_CODE_BYTES = 8_000
MAX_CODE_LINES = 300
# Behind many spaces code is out of sight.
MAX_LINE_CHARS = 200


class Reason(StrEnum):
    TOO_LARGE = "too_large"
    # Something in it cannot be seen, or looks like something else.
    HIDDEN_TEXT = "hidden_text"
    # A mark of ours stands for a secret nobody knows.
    REDACTED = "redacted"
    NOT_PYTHON = "not_python"
    IMPORT = "import"
    BUILTIN = "builtin"
    PRIVATE_ACCESS = "private_access"
    # Files, network, processes, waiting, or the insides of Python.
    FORBIDDEN_NAME = "forbidden_name"
    PATCH = "patch"
    FIXTURE = "fixture"
    # A skipped test is none.
    MARK = "mark"
    PYTEST_HOOK = "pytest_hook"
    ENDLESS_LOOP = "endless_loop"
    NO_TEST = "no_test"
    NO_ASSERTION = "no_assertion"
    # It does not even import what it is for.
    OTHER_TARGET = "other_target"


@dataclass(frozen=True)
class Accepted:
    # The names of the test functions.
    tests: tuple[str, ...]


@dataclass(frozen=True)
class Rejected:
    """Has nothing of the code in it, so it can be logged and stored."""

    reason: Reason
    # None: it is about all of it.
    line: int | None


_ALLOWED: dict[str, frozenset[str]] = {
    "__future__": frozenset({"annotations"}),
    # Not in here: skip, xfail, exit, importorskip, main, and the classes of plugins.
    "pytest": frozenset(
        {"approx", "fixture", "mark", "param", "raises", "warns", "MonkeyPatch"}
        | {"CaptureFixture", "LogCaptureFixture"}
    ),
    "unittest.mock": frozenset(
        {"ANY", "AsyncMock", "DEFAULT", "MagicMock", "Mock", "PropertyMock", "call"}
        | {"create_autospec", "mock_open", "patch", "sentinel"}
    ),
    # Only to call what is async. No sleep, no connections, no subprocesses.
    "asyncio": frozenset(
        {"CancelledError", "Event", "Lock", "Queue", "TimeoutError", "gather", "run"}
    ),
    # Values and how they are put together: none of these reaches anything outside.
    "collections": frozenset(
        {"ChainMap", "Counter", "OrderedDict", "defaultdict", "deque", "namedtuple"}
    ),
    "collections.abc": frozenset(
        {"AsyncIterator", "Awaitable", "Callable", "Generator", "Iterable"}
        | {"Iterator", "Mapping", "Sequence"}
    ),
    "contextlib": frozenset({"nullcontext"}),
    "copy": frozenset({"copy", "deepcopy"}),
    "dataclasses": frozenset(
        {"FrozenInstanceError", "asdict", "astuple", "dataclass", "field", "replace"}
    ),
    "datetime": frozenset({"UTC", "date", "datetime", "time", "timedelta", "timezone"}),
    "decimal": frozenset(
        {"Decimal", "InvalidOperation", "ROUND_CEILING", "ROUND_DOWN", "ROUND_FLOOR"}
        | {"ROUND_HALF_EVEN", "ROUND_HALF_UP", "ROUND_UP"}
    ),
    "enum": frozenset({"Enum", "IntEnum", "StrEnum", "auto"}),
    "fractions": frozenset({"Fraction"}),
    "functools": frozenset({"partial", "reduce"}),
    # In memory only. Not io.open, which is open.
    "io": frozenset({"BytesIO", "StringIO"}),
    # Not count, cycle and repeat: they never end.
    "itertools": frozenset(
        {"accumulate", "chain", "combinations", "permutations", "product"}
    ),
    "json": frozenset({"JSONDecodeError", "dumps", "loads"}),
    "math": frozenset(
        {"ceil", "e", "floor", "gcd", "inf", "isclose", "isfinite", "isinf", "isnan"}
        | {"log", "nan", "pi", "prod", "sqrt"}
    ),
    # Only how a path is written. Path itself can read and write files.
    "pathlib": frozenset({"PurePath", "PurePosixPath", "PureWindowsPath"}),
    "re": frozenset(
        {"IGNORECASE", "MULTILINE", "escape", "findall", "fullmatch", "match"}
        | {"search"}
    ),
    "string": frozenset(
        {"ascii_letters", "ascii_lowercase", "ascii_uppercase", "digits"}
        | {"punctuation"}
    ),
    "types": frozenset({"MappingProxyType", "SimpleNamespace"}),
    "typing": frozenset({"Any", "NamedTuple", "TypedDict", "cast"}),
    "uuid": frozenset({"UUID", "uuid4"}),
}

_SAFE_BUILTINS = frozenset(
    {"abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes", "callable"}
    | {"chr", "classmethod", "complex", "dict", "divmod", "enumerate", "filter"}
    | {"float", "format", "frozenset", "getattr", "hasattr", "hash", "hex", "id"}
    | {"int", "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min"}
    | {"next", "object", "oct", "ord", "pow", "print", "property", "range", "repr"}
    | {"reversed", "round", "set", "slice", "sorted", "staticmethod", "str", "sum"}
    | {"super", "tuple", "type", "zip", "Ellipsis", "NotImplemented"}
) | {
    name
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
}
# Every other name that Python knows without an import: open, eval, exec, compile,
# input, globals, vars, setattr and so on. Also what a later version adds.
_OTHER_BUILTINS = frozenset(dir(builtins)) - _SAFE_BUILTINS

# Of an object whose type is not known.
_NEVER = frozenset(
    # Modules. From one of them every other one can be reached.
    {"builtins", "ctypes", "environ", "importlib", "modules", "multiprocessing"}
    | {"os", "shutil", "signal", "socket", "subprocess", "sys", "threading"}
    # Files
    | {"chmod", "hardlink_to", "mkdir", "open", "read_bytes", "read_text", "rmdir"}
    | {"symlink_to", "touch", "unlink", "write_bytes", "write_text"}
    # Processes and network
    | {"Popen", "create_connection", "popen", "system", "urlopen", "urlretrieve"}
    # Waiting
    | {"sleep"}
    # From an error or a generator to the variables of whoever called
    | {"frame", "tb", "traceback"}
    # pytest: other fixtures, other folders, other files, no test
    | {"chdir", "config", "getfixturevalue", "importorskip", "request", "skip"}
    | {"skipif", "syspath_prepend", "xfail"}
)
_FRAME = re.compile(r"(?:f|tb|gi|cr|ag|co)_[a-z]+")
# Both belong to a namedtuple. The underscore only keeps them apart from its fields.
_PUBLIC_UNDERSCORE = frozenset({"_asdict", "_replace"})
_OWN_DUNDERS = frozenset(
    f"__{name}__"
    for name in (
        *("init", "eq", "hash", "repr", "str", "bool", "len", "contains", "getitem"),
        *("iter", "next", "aiter", "anext", "enter", "exit", "aenter", "aexit"),
        "call",
    )
)

_MARKS = frozenset({"parametrize", "asyncio", "anyio"})
# tmp_path is missing: it is there to write files. request leads to the configuration.
_FIXTURES = frozenset({"monkeypatch", "capsys", "caplog"})
_CONFIGURATION = frozenset({"collect_ignore", "collect_ignore_glob"})
_ENVIRONMENT = "os.environ"

_COOKIE = re.compile(r"coding[:=]")
_ALSO_INVISIBLE = re.compile("[\u034f\u115f\u1160\u3164\uffa0\ufe00-\ufe0f]")
_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_Loop = ast.For | ast.AsyncFor | ast.While
_Problem = tuple[int, Reason]


def validate(
    code: str, *, module: str, importable: Collection[str], tested: str
) -> Accepted | Rejected:
    """``importable``: what the test may import from ``module``. ``tested``: the one of
    these it has to import, so the class if the target is a method."""
    problem = _about_the_text(code)
    if problem is not None:
        return problem
    tree = parse_python(code)
    if tree is None:
        return Rejected(Reason.NOT_PYTHON, None)
    try:
        line = _other_letters(code)
    except (tokenize.TokenError, SyntaxError):
        # The two do not agree on what this is. Then nobody should run it.
        return Rejected(Reason.NOT_PYTHON, None)
    if line is not None:
        return Rejected(Reason.HIDDEN_TEXT, line)
    checker = _Checker(tree, module, frozenset(importable))
    problems = sorted(checker.problems())
    if problems:
        return Rejected(problems[0][1], problems[0][0])
    tests = list(_tests(tree))
    if not tests:
        return Rejected(Reason.NO_TEST, None)
    for test in tests:
        if not checker.asserts(test):
            return Rejected(Reason.NO_ASSERTION, test.lineno)
    if (module, tested) not in checker.names.values():
        return Rejected(Reason.OTHER_TARGET, None)
    return Accepted(tuple(test.name for test in tests))


# --- The text -------------------------------------------------------------------------


def _about_the_text(code: str) -> Rejected | None:
    lines = code.split("\n")
    if (
        len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES
        or len(lines) > MAX_CODE_LINES
    ):
        return Rejected(Reason.TOO_LARGE, None)
    for number, line in enumerate(lines, 1):
        if len(line) > MAX_LINE_CHARS:
            return Rejected(Reason.TOO_LARGE, number)
        # In the first two lines Python looks for the encoding of the file. With
        # another one it would read other code than what was checked here.
        if any(map(_is_unseen, line)) or (number <= 2 and _COOKIE.search(line)):
            return Rejected(Reason.HIDDEN_TEXT, number)
        if "[REDACTED:" in line:
            return Rejected(Reason.REDACTED, number)
    return None


def _is_unseen(char: str) -> bool:
    return char != "\t" and (
        unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")
        or _ALSO_INVISIBLE.match(char) is not None
    )


def _other_letters(code: str) -> int | None:
    """A name with a letter that only looks like the usual one. ``ast`` gives the name
    Python uses, the reader sees another one."""
    for token in tokenize.generate_tokens(io.StringIO(code).readline):
        if token.type == tokenize.NAME and not token.string.isascii():
            return token.start[0]
    return None


# --- The code -------------------------------------------------------------------------


def _tests(tree: ast.Module) -> Iterator[_FunctionNode]:
    """What pytest would find."""
    for node in tree.body:
        inside = [node]
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            inside = node.body
        for one in inside:
            if isinstance(one, _FunctionNode) and one.name.startswith("test"):
                yield one


class _Checker:
    def __init__(
        self, tree: ast.Module, module: str, importable: frozenset[str]
    ) -> None:
        self._tree = tree
        self._module = module
        self._importable = importable
        # Local name -> (module, name in it), for what was imported. ("pytest", None)
        # is the module itself. Scopes are not looked at: a name that was imported
        # anywhere is taken for that everywhere, which only makes it stricter.
        self.names: dict[str, tuple[str, str | None]] = {}
        self._parents = {
            child: node
            for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)
        }

    def problems(self) -> Iterator[_Problem]:
        nodes = list(ast.walk(self._tree))
        for node in nodes:
            if isinstance(node, ast.Import | ast.ImportFrom):
                yield from self._import(node)
        fixtures = _FIXTURES | {
            node.name
            for node in nodes
            if isinstance(node, _FunctionNode) and self._is_fixture(node)
        }
        for node in nodes:
            if isinstance(node, ast.Name):
                yield from self._name(node)
            elif isinstance(node, ast.Attribute):
                yield from self._attribute(node)
            elif isinstance(node, ast.Call):
                yield from self._call(node)
            elif isinstance(node, _FunctionNode | ast.ClassDef):
                yield from self._definition(node, fixtures)
            elif isinstance(node, ast.While) and _never_ends(node):
                yield node.lineno, Reason.ENDLESS_LOOP
            elif isinstance(node, ast.MatchClass):
                # ``case object(__globals__=x)`` is an access to an attribute too. In
                # ``case A(x)`` the class decides at run time which one it is.
                if node.patterns:
                    yield node.lineno, Reason.PRIVATE_ACCESS
                for name in node.kwd_attrs:
                    reason = _about_attribute(name)
                    if reason is not None:
                        yield node.lineno, reason
            if isinstance(node, _Binding):
                bound = _bound_by(node)
                if bound is not None and (_is_hook(bound) or bound.startswith("__")):
                    yield node.lineno, Reason.PYTEST_HOOK

    def asserts(self, test: _FunctionNode) -> bool:
        """Something in it can fail. ``assert True`` cannot."""
        for node in ast.walk(test):
            if isinstance(node, ast.Assert):
                if not isinstance(node.test, ast.Constant | ast.Tuple):
                    return True
            elif isinstance(node, ast.Call) and (
                self._meaning(node.func) in (("pytest", "raises"), ("pytest", "warns"))
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr.startswith("assert_")
                )
            ):
                return True
        return False

    # --- Imports ---

    def _import(self, node: ast.Import | ast.ImportFrom) -> Iterator[_Problem]:
        for alias in node.names:
            meaning: tuple[str, str | None] | None = None
            if isinstance(node, ast.Import):
                # Not ``import a.b``: that gives the name ``a``, with all of it.
                if "." not in alias.name or alias.asname is not None:
                    meaning = (alias.name, None)
                allowed = alias.name in _ALLOWED
            elif node.level or node.module is None:
                allowed = False
            elif (node.module, alias.name) == ("unittest", "mock"):
                meaning, allowed = ("unittest.mock", None), True
            elif (node.module, alias.name) == ("collections", "abc"):
                meaning, allowed = ("collections.abc", None), True
            else:
                meaning = (node.module, alias.name)
                allowed = alias.name in self._names_of(node.module)
            local = alias.asname or alias.name
            if (
                not allowed
                or meaning is None
                # Two things under one name: then nobody knows which one is meant.
                or self.names.setdefault(local, meaning) != meaning
            ):
                yield node.lineno, Reason.IMPORT

    def _names_of(self, module: str) -> frozenset[str]:
        # The module under test first: nothing else counts if it has such a name.
        return (
            self._importable
            if module == self._module
            else _ALLOWED.get(module, frozenset())
        )

    def _meaning(self, node: ast.expr) -> tuple[str, str | None] | None:
        """What an expression stands for, if it was imported."""
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            base = self.names.get(node.value.id)
            if base is not None and base[1] is None:
                return base[0], node.attr
        return None

    # --- Names ---

    def _name(self, node: ast.Name) -> Iterator[_Problem]:
        name, parent = node.id, self._parents[node]
        if name.startswith("__"):
            yield node.lineno, Reason.PRIVATE_ACCESS
        elif name in _OTHER_BUILTINS:
            yield node.lineno, Reason.BUILTIN
        elif name in ("getattr", "hasattr") and not (
            isinstance(parent, ast.Call) and parent.func is node
        ):
            # Under another name it would not be recognised.
            yield node.lineno, Reason.BUILTIN
        elif _is_hook(name) and isinstance(node.ctx, ast.Store):
            yield node.lineno, Reason.PYTEST_HOOK
        meaning = self.names.get(name)
        if meaning is not None:
            if meaning[1] is None and not (
                isinstance(parent, ast.Attribute) and isinstance(node.ctx, ast.Load)
            ):
                # A module as a value could go anywhere.
                yield node.lineno, Reason.IMPORT
            yield from self._imported(node, meaning)

    def _attribute(self, node: ast.Attribute) -> Iterator[_Problem]:
        reason = _about_attribute(node.attr)
        if reason is not None:
            yield node.lineno, reason
        if node.attr in ("setattr", "delattr"):
            parent = self._parents[node]
            if not (isinstance(parent, ast.Call) and parent.func is node):
                yield node.lineno, Reason.PATCH
        meaning = self._meaning(node)
        if meaning is not None:
            if meaning[1] not in self._names_of(meaning[0]):
                yield node.lineno, Reason.IMPORT
            yield from self._imported(node, meaning)

    def _imported(
        self, node: ast.Name | ast.Attribute, meaning: tuple[str, str | None]
    ) -> Iterator[_Problem]:
        """Two imported things are more than a value."""
        parent = self._parents[node]
        if meaning == ("pytest", "mark"):
            if not isinstance(parent, ast.Attribute) or parent.attr not in _MARKS:
                yield node.lineno, Reason.MARK
        elif meaning == ("unittest.mock", "patch"):
            use: ast.AST = node
            if isinstance(parent, ast.Attribute):
                if parent.attr not in ("object", "dict", "multiple"):
                    yield node.lineno, Reason.PATCH
                    return
                use, parent = parent, self._parents[parent]
            if not (isinstance(parent, ast.Call) and parent.func is use):
                yield node.lineno, Reason.PATCH
                return
            # Only ``with patch(...)`` and ``@patch(...)``. Everything else would have
            # the patcher in hand, and it knows the module and what was in it.
            around = self._parents[parent]
            if not (
                isinstance(around, ast.withitem)
                or (
                    isinstance(around, _FunctionNode | ast.ClassDef)
                    and parent in around.decorator_list
                )
            ):
                yield node.lineno, Reason.PATCH
            kind = (
                use.attr if isinstance(use, ast.Attribute) and use is not node else ""
            )
            if not self._may_patch(parent, kind):
                yield node.lineno, Reason.PATCH

    def _may_patch(self, call: ast.Call, kind: str) -> bool:
        if kind == "object":
            return True
        # A name in a string is imported, whatever it is.
        goal = _text(call.args[0]) if call.args else None
        if goal is None:
            return False
        return self._is_ours(goal) or (kind == "dict" and goal == _ENVIRONMENT)

    def _is_ours(self, goal: str) -> bool:
        # Not ``module.__dict__``: that is everything the module has imported.
        return goal.startswith(f"{self._module}.") and "__" not in goal

    # --- Calls ---

    def _call(self, node: ast.Call) -> Iterator[_Problem]:
        func = node.func
        if isinstance(func, ast.Name) and func.id in ("getattr", "hasattr"):
            name = _text(node.args[1]) if len(node.args) > 1 else None
            if name is None or _about_attribute(name) is not None:
                yield node.lineno, Reason.BUILTIN
        elif isinstance(func, ast.Name) and func.id == "type":
            # With three arguments it makes a class out of texts.
            if len(node.args) != 1 or node.keywords:
                yield node.lineno, Reason.BUILTIN
        elif isinstance(func, ast.Attribute) and func.attr in ("setattr", "delattr"):
            # ``setattr("module.name", value)`` imports it, as patch does. With the
            # object in front there is one argument more.
            wanted = 3 if func.attr == "setattr" else 2
            goal = _text(node.args[0]) if node.args else None
            starred = any(isinstance(one, ast.Starred) for one in node.args)
            if starred or (
                len(node.args) < wanted and not (goal and self._is_ours(goal))
            ):
                yield node.lineno, Reason.PATCH

    # --- Definitions ---

    def _is_fixture(self, node: _FunctionNode) -> bool:
        return any(
            self._meaning(one.func if isinstance(one, ast.Call) else one)
            == ("pytest", "fixture")
            for one in node.decorator_list
        )

    def _definition(
        self, node: _FunctionNode | ast.ClassDef, fixtures: frozenset[str]
    ) -> Iterator[_Problem]:
        if _is_hook(node.name):
            yield node.lineno, Reason.PYTEST_HOOK
        if node.name.startswith("__") and node.name not in _OWN_DUNDERS:
            yield node.lineno, Reason.PRIVATE_ACCESS
        if isinstance(node, ast.ClassDef):
            return
        if not (node.name.startswith("test") or self._is_fixture(node)):
            return
        given = fixtures | self._from_decorators(node)
        arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        if isinstance(self._parents[node], ast.ClassDef):
            arguments = arguments[1:]
        # The mocks of ``@patch`` have names of their own. Everything else pytest
        # would look for, also in files that are not part of this test.
        mocks = sum(self._gives_mock(one) for one in node.decorator_list)
        unknown = [one for one in arguments if one.arg not in given]
        if len(unknown) > mocks or any(one.arg in _REFUSED for one in unknown):
            yield node.lineno, Reason.FIXTURE

    def _gives_mock(self, decorator: ast.expr) -> bool:
        if not isinstance(decorator, ast.Call):
            return False
        func = decorator.func
        if isinstance(func, ast.Attribute) and func.attr == "object":
            func = func.value
        return self._meaning(func) == ("unittest.mock", "patch")

    def _from_decorators(self, node: _FunctionNode) -> set[str]:
        """The arguments that ``parametrize`` gives."""
        found: set[str] = set()
        for one in node.decorator_list:
            if (
                isinstance(one, ast.Call)
                and isinstance(one.func, ast.Attribute)
                and one.func.attr == "parametrize"
                and one.args
            ):
                names = one.args[0]
                if isinstance(names, ast.Tuple | ast.List):
                    found.update(filter(None, map(_text, names.elts)))
                else:
                    found.update(
                        name.strip() for name in (_text(names) or "").split(",")
                    )
        return found


# Even where a mock could have that name.
_REFUSED = frozenset(
    {"request", "pytester", "testdir", "pytestconfig", "cache", "tmp_path", "tmpdir"}
    | {"tmp_path_factory", "tmpdir_factory"}
)


def _text(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _about_attribute(name: str) -> Reason | None:
    if name.startswith("_") and name not in _PUBLIC_UNDERSCORE:
        return Reason.PRIVATE_ACCESS
    if name in _NEVER or _FRAME.fullmatch(name):
        return Reason.FORBIDDEN_NAME
    return None


def _is_hook(name: str) -> bool:
    return name.startswith("pytest_") or name in _CONFIGURATION


# These give a value to a name without an ``ast.Name``.
_Binding = (
    ast.alias | ast.ExceptHandler | ast.MatchAs | ast.MatchStar | ast.MatchMapping
)


def _bound_by(node: _Binding) -> str | None:
    if isinstance(node, ast.alias):
        return node.asname or node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return node.name


def _never_ends(loop: ast.While) -> bool:
    """``while True`` from which nothing leads out."""
    if not isinstance(loop.test, ast.Constant) or not loop.test.value:
        return False
    waiting: list[tuple[ast.AST, bool]] = [(one, True) for one in loop.body]
    while waiting:
        node, own = waiting.pop()
        if isinstance(node, ast.Return | ast.Raise) or (
            own and isinstance(node, ast.Break)
        ):
            return False
        if isinstance(node, _FunctionNode | ast.Lambda | ast.ClassDef):
            continue
        # A break in an inner loop only ends that one. Its ``else`` is outside of it.
        outside: list[ast.stmt] = []
        if isinstance(node, _Loop):
            own_inside, outside = False, node.orelse
        else:
            own_inside = own
        for child in ast.iter_child_nodes(node):
            waiting.append((child, own if child in outside else own_inside))
    return True
