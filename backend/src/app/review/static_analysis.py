"""What ruff and bandit say about the changed files.

Both tools only READ Python: ruff has its own parser, bandit uses ``ast``. Nothing
of a repository is ever imported or run. Still, the text comes from a stranger, and
two programs work on it. So:

- They see a fresh folder with files under our own names (``f0001.py``), and
  nothing else. No name from the repository is in a path or in a command line.
- No settings of the repository count: no configuration file is written there, both
  are told to read none, and ``# noqa`` and ``# nosec`` are ignored. Whoever writes
  the code does not decide what is found in it.
- Their environment is built from nothing. Ours has the keys of this application.
- Limits for time and for output. At a limit, or if the review is cancelled, the
  process is killed together with everything it started.
- Their messages may quote the code. A message that does is replaced by the name of
  the rule, the others go through ``redact``. What they write to stderr is not even
  read, and nothing is logged here.

**The rules are a fixed list: real bugs and security, no style.** The table
is ``_RUFF_GROUPS`` and, for bandit, ``_BANDIT_LEVELS`` and ``_BANDIT_CONFIDENCE``.
Neither tool can say "critical": that takes somebody who knows what the code is for.

If a tool fails, the result says so, and what the other one found is still there.
"""

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from ruff import find_ruff_bin  # type: ignore[import-untyped]

from app.review.findings import Category, Finding, Severity, Source
from app.review.redaction import redact

# For each tool.
MAX_OUTPUT_BYTES = 5_000_000
MAX_TITLE_CHARS = 100
MAX_MESSAGE_CHARS = 500
# To be gone after it was killed.
_KILL_SECONDS = 5.0


class Failure(StrEnum):
    """Why there is nothing, or not everything, from a tool."""

    NOT_STARTED = "not_started"
    TIMED_OUT = "timed_out"
    TOO_MUCH_OUTPUT = "too_much_output"
    CRASHED = "crashed"
    # Not the JSON we know. What could be read is in the findings.
    ODD_OUTPUT = "odd_output"


@dataclass(frozen=True)
class AnalysisResult:
    findings: tuple[Finding, ...]
    failed: Mapping[Source, Failure]
    # Files that at least one tool could not read, mostly because of a syntax error.
    unread: frozenset[str]


# --- The rules ------------------------------------------------------------------------

_Rating = tuple[Severity, Category, float]

INVALID_SYNTAX = "invalid-syntax"

_RUFF_GROUPS: tuple[tuple[_Rating, str], ...] = (
    (
        # Fails as soon as the line runs.
        (Severity.HIGH, Category.BUG, 0.9),
        "F501 F502 F503 F505 F506 F507 F508 F509 F521 F524 F525 F621 F622 F633 F701"
        " F702 F704 F706 F707 F821 F822 F823 F901 B016 B026 B030 PLE0100 PLE0101"
        " PLE0115 PLE0117 PLE0118 PLE0237 PLE0241 PLE0302 PLE0303 PLE0305 PLE0307"
        " PLE0308 PLE0309 PLE0604 PLE0605 PLE0643 PLE0704 PLE1132 PLE1142 PLE1205"
        " PLE1206 PLE1300 PLE1307 PLE1507 PLE1519 PLE1520 PLE1700 PLW1501 RUF008"
        " RUF016 RUF026",
    ),
    (
        # Runs, but hardly does what was meant.
        (Severity.MEDIUM, Category.BUG, 0.8),
        "F402 F504 F522 F523 F601 F602 F631 F632 F634 F811 B002 B003 B005 B006 B012"
        " B015 B020 B021 B022 B023 B025 B029 B031 B032 B035 B039 PLE1310 PLW0127"
        " PLW0128 PLW0129 PLW0133 PLW0177 PLW0245 PLW0711 PLW1507 PLW1508 PLW2101"
        " RUF006 RUF018 RUF024 RUF034",
    ),
    (
        # Stops the whole event loop.
        (Severity.MEDIUM, Category.PERFORMANCE, 0.8),
        "ASYNC210 ASYNC212 ASYNC220 ASYNC221 ASYNC222 ASYNC230 ASYNC250 ASYNC251",
    ),
    ((Severity.LOW, Category.MAINTAINABILITY, 0.7), "E722"),
)
_RUFF_RULES: Mapping[str, _Rating] = {
    code: rating for rating, codes in _RUFF_GROUPS for code in codes.split()
}
_SYNTAX_ERROR: _Rating = (Severity.HIGH, Category.BUG, 0.95)

# Left out: every import of a module that CAN be misused (B4..), every call of a
# program (B603, B606, B607), `assert` (B101), `random` (B311), and `except: pass`
# (B110, B112). True nearly everywhere, and useful nearly nowhere.
_BANDIT_RULES = tuple(
    code
    for codes in (
        "B102 B103 B104 B105 B106 B107 B108 B113 B201 B202 B301 B302 B303 B304",
        "B305 B306 B307 B308 B310 B312 B313 B314 B315 B316 B317 B318 B319 B321",
        "B323 B324 B501 B502 B503 B504 B505 B506 B507 B508 B509 B601 B602 B604",
        "B605 B608 B609 B610 B611 B612 B613 B614 B615 B701 B702 B703 B704",
    )
    for code in codes.split()
)
_BANDIT_LEVELS = {
    "HIGH": Severity.HIGH,
    "MEDIUM": Severity.MEDIUM,
    "LOW": Severity.LOW,
}
# "Low" is below what is shown, unless somebody else sees the same (see merge.py).
_BANDIT_CONFIDENCE = {"HIGH": 0.9, "MEDIUM": 0.7, "LOW": 0.4}
# Their messages repeat the password they found.
_QUOTES_A_SECRET = frozenset({"B105", "B106", "B107"})


# --- Reading what they say ------------------------------------------------------------


@dataclass(frozen=True)
class WrittenFile:
    """One file in the folder, under our name."""

    path: str
    # For each line as Python counts them: its number in git. A single \r is the end
    # of a line for Python, and none for git.
    numbers: tuple[int, ...] = field(repr=False)

    @classmethod
    def of(cls, path: str, text: str) -> "WrittenFile":
        last = max(1, text.count("\n") + (not text.endswith("\n")))
        number = 1
        numbers = [1]
        for end in re.finditer(r"\r\n|\r|\n", text):
            number += end.group() != "\r"
            # Also for what is reported behind the last line.
            numbers.append(min(number, last))
        return cls(path, tuple(numbers))

    def number(self, line: int) -> int:
        return self.numbers[min(line, len(self.numbers)) - 1]


@dataclass(frozen=True)
class Parsed:
    findings: tuple[Finding, ...]
    unread: frozenset[str] = frozenset()
    # False: there was something in it that we do not know.
    is_complete: bool = True


class _OddError(Exception):
    """Carries nothing: it would be output of a tool."""


def parse_ruff(output: bytes, files: Mapping[str, WrittenFile]) -> Parsed:
    try:
        entries = _list(_json(output))
    except _OddError:
        return Parsed((), is_complete=False)
    found, is_complete = _each(entries, lambda entry: _from_ruff(entry, files))
    findings: list[Finding] = []
    broken: set[str] = set()
    for finding in found:
        if finding.rule == INVALID_SYNTAX:
            # The first one is the mistake, the others mostly follow from it.
            if finding.path in broken:
                continue
            broken.add(finding.path)
        findings.append(finding)
    return Parsed(tuple(findings), is_complete=is_complete)


def parse_bandit(output: bytes, files: Mapping[str, WrittenFile]) -> Parsed:
    try:
        report = _dict(_json(output))
        entries, errors = _list(report.get("results")), _list(report.get("errors"))
    except _OddError:
        return Parsed((), is_complete=False)
    findings, is_complete = _each(entries, lambda entry: _from_bandit(entry, files))
    unread = set()
    for error in errors:
        try:
            unread.add(_file(_dict(error).get("filename"), files).path)
        except _OddError:
            is_complete = False
    return Parsed(findings, frozenset(unread), is_complete)


def _each(
    entries: Sequence[object], read: Callable[[object], Finding]
) -> tuple[tuple[Finding, ...], bool]:
    findings = []
    is_complete = True
    for entry in entries:
        try:
            findings.append(read(entry))
        except _OddError:
            is_complete = False
    return tuple(findings), is_complete


def _from_ruff(raw: object, files: Mapping[str, WrittenFile]) -> Finding:
    entry = _dict(raw)
    rule = entry.get("code")
    if rule is None or rule == INVALID_SYNTAX:
        rule, rating = INVALID_SYNTAX, _SYNTAX_ERROR
    elif isinstance(rule, str) and rule in _RUFF_RULES:
        rating = _RUFF_RULES[rule]
    else:
        raise _OddError
    first = _line(_dict(entry.get("location")).get("row"))
    end = _dict(entry.get("end_location"))
    last = _line(end.get("row"))
    if last > first and end.get("column") == 1:
        # It ends with the line break of the line before.
        last -= 1
    return _finding(
        _file(entry.get("filename"), files),
        (first, last),
        rating,
        Source.RUFF,
        rule,
        name=entry.get("name"),
        message=entry.get("message"),
    )


def _from_bandit(raw: object, files: Mapping[str, WrittenFile]) -> Finding:
    entry = _dict(raw)
    rule = entry.get("test_id")
    if not isinstance(rule, str) or rule not in _BANDIT_RULES:
        raise _OddError
    try:
        rating = (
            _BANDIT_LEVELS[str(entry.get("issue_severity"))],
            Category.SECURITY,
            _BANDIT_CONFIDENCE[str(entry.get("issue_confidence"))],
        )
    except KeyError:
        raise _OddError from None
    first = _line(entry.get("line_number"))
    last = max([first, *map(_line, _list(entry.get("line_range")))])
    return _finding(
        _file(entry.get("filename"), files),
        (first, last),
        rating,
        Source.BANDIT,
        rule,
        name=entry.get("test_name"),
        message=entry.get("issue_text"),
    )


def _finding(
    file: WrittenFile,
    lines: tuple[int, int],
    rating: _Rating,
    source: Source,
    rule: str,
    *,
    name: object,
    message: object,
) -> Finding:
    severity, category, confidence = rating
    text = _message(rule, name, message)
    first, last = file.number(lines[0]), file.number(lines[1])
    return Finding(
        path=file.path,
        line=first,
        end_line=max(first, last),
        severity=severity,
        category=category,
        source=source,
        confidence=confidence,
        title=_short(text.split(". ")[0].rstrip("."), MAX_TITLE_CHARS),
        message=_short(text, MAX_MESSAGE_CHARS),
        rule=rule,
    )


# What may stand between backticks: a name, or a sign such as `==`.
_HARMLESS_QUOTE = re.compile(r"[\w.]{1,80}|[=!<>+\-*/%|&~@\[\](){}:,. ]{1,10}")
_RULE_NAME = re.compile(r"[a-z][a-z0-9_\-]{0,80}")


def _message(rule: str, name: object, message: object) -> str:
    if not isinstance(name, str) or not isinstance(message, str):
        raise _OddError
    # One line, and nothing in it that the eye does not see.
    text = "".join(char for char in " ".join(message.split()) if char.isprintable())
    quotes = text.split("`")
    if (
        text
        and rule not in _QUOTES_A_SECRET
        and len(quotes) % 2 == 1
        and all(_HARMLESS_QUOTE.fullmatch(quote) for quote in quotes[1::2])
    ):
        # As a comment: that is how `redact` knows that it is no code.
        return redact(f"# {text}").text.removeprefix("# ")
    if _RULE_NAME.fullmatch(name) is None:
        raise _OddError
    return re.sub(r"[_\-]", " ", name).capitalize()


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - 3].rstrip()}..."


def _json(output: bytes) -> object:
    with contextlib.suppress(ValueError, RecursionError):
        parsed: object = json.loads(output)
        return parsed
    # Not inside an `except`: that error knows the text.
    raise _OddError


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _OddError
    return value


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise _OddError
    return value


def _line(value: object) -> int:
    if type(value) is not int or value < 1:
        raise _OddError
    return value


def _file(value: object, files: Mapping[str, WrittenFile]) -> WrittenFile:
    # Ruff gives the whole path, bandit ./f0001.py or .\f0001.py.
    name = re.split(r"[/\\]", value)[-1] if isinstance(value, str) else ""
    if name not in files:
        raise _OddError
    return files[name]


# --- Running them ---------------------------------------------------------------------


@dataclass(frozen=True)
class _Tool:
    source: Source
    command: Callable[[], Sequence[str]]
    parse: Callable[[bytes, Mapping[str, WrittenFile]], Parsed]


def _ruff_command() -> Sequence[str]:
    return [
        str(find_ruff_bin()),
        "check",
        "--isolated",
        "--no-cache",
        "--no-fix",
        "--no-preview",
        "--ignore-noqa",
        "--exit-zero",
        "--output-format=json",
        # The newest: we do not know the version, and what is valid in one of them
        # is no syntax error.
        "--target-version=py313",
        f"--select={','.join(_RUFF_RULES)}",
        "--",
    ]


def _bandit_command() -> Sequence[str]:
    return [
        sys.executable,
        # Isolated: no PYTHON... variable, and no module from the current folder.
        "-I",
        "-X",
        "utf8",
        "-m",
        "bandit",
        "--quiet",
        "--format=json",
        "--exit-zero",
        "--ignore-nosec",
        f"--tests={','.join(_BANDIT_RULES)}",
        "--",
    ]


_RUFF = _Tool(Source.RUFF, _ruff_command, parse_ruff)
_BANDIT = _Tool(Source.BANDIT, _bandit_command, parse_bandit)


async def analyse(files: Mapping[str, str], *, timeout: float) -> AnalysisResult:
    """``files``: the whole text of each changed file, by its path. ``timeout``: the
    seconds that each of the two tools may take."""
    if not files:
        return AnalysisResult((), {}, frozenset())
    findings: list[Finding] = []
    failed: dict[Source, Failure] = {}
    unread: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="codesage_") as folder:
        code, home = Path(folder, "code"), Path(folder, "home")
        code.mkdir()
        home.mkdir()
        written: dict[str, WrittenFile] = {}
        for number, (path, text) in enumerate(files.items(), start=1):
            name = f"f{number:04}.py"
            try:
                content = text.encode("utf-8")
            except UnicodeEncodeError:
                # Half a character: it cannot be in a file.
                unread.add(path)
                continue
            (code / name).write_bytes(content)
            written[name] = WrittenFile.of(path, text)
        # One after the other: memory is short where this runs.
        for tool in (_RUFF, _BANDIT) if written else ():
            result, failure = await _run_tool(tool, written, code, home, timeout)
            findings += result.findings
            unread |= result.unread
            if failure is not None:
                failed[tool.source] = failure
    return AnalysisResult(tuple(findings), failed, frozenset(unread))


async def _run_tool(
    tool: _Tool,
    files: Mapping[str, WrittenFile],
    code: Path,
    home: Path,
    timeout: float,
) -> tuple[Parsed, Failure | None]:
    findings: list[Finding] = []
    unread: set[str] = set()
    command = tool.command()

    async def run(names: Sequence[str]) -> Failure | None:
        output = await _output([*command, *names], code, home)
        if isinstance(output, Failure):
            return output
        parsed = tool.parse(output, files)
        findings.extend(parsed.findings)
        unread.update(parsed.unread)
        return None if parsed.is_complete else Failure.ODD_OUTPUT

    async def run_all() -> Failure | None:
        failure = await run(list(files))
        if failure is not Failure.CRASHED or len(files) == 1:
            return failure
        # One file is enough for that (for ruff: a few thousand brackets in each
        # other). It must not take the others with it.
        failures = {name: await run([name]) for name in files}
        crashed = [name for name in files if failures[name] is Failure.CRASHED]
        unread.update(files[name].path for name in crashed)
        if len(crashed) == len(files):
            return Failure.CRASHED
        others = (failures[name] for name in files if name not in crashed)
        return next((other for other in others if other is not None), None)

    try:
        async with asyncio.timeout(timeout):
            failure = await run_all()
    except TimeoutError:
        failure = Failure.TIMED_OUT
    return Parsed(tuple(findings), frozenset(unread)), failure


def _environment(home: Path) -> dict[str, str]:
    """Nothing of ours but where Windows is: programs do not start without it."""
    place = str(home)
    environment = dict.fromkeys(
        (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "TMPDIR",
            "TEMP",
            "TMP",
        ),
        place,
    )
    if "SYSTEMROOT" in os.environ:
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return environment


async def _output(argv: Sequence[str], code: Path, home: Path) -> bytes | Failure:
    """What it writes to stdout. Whatever happens, it is gone afterwards."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=code,
            env=_environment(home),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            # Its own group, to find everything that it starts.
            start_new_session=True,
            creationflags=_no_window(),
        )
    except (OSError, NotImplementedError):
        # The second one: an event loop that cannot start programs.
        return Failure.NOT_STARTED
    try:
        output = bytearray()
        async for chunk in _chunks(process):
            output += chunk
            if len(output) > MAX_OUTPUT_BYTES:
                return Failure.TOO_MUCH_OUTPUT
        return bytes(output) if await process.wait() == 0 else Failure.CRASHED
    finally:
        if process.returncode is None:
            _kill_all_of(process.pid)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_KILL_SECONDS):
                    # What is still in the pipe would keep it open.
                    async for _ in _chunks(process):
                        pass
                    await process.wait()


async def _chunks(process: asyncio.subprocess.Process) -> AsyncIterator[bytes]:
    assert process.stdout is not None  # noqa: S101  (asked for with PIPE)
    while chunk := await process.stdout.read(65_536):
        yield chunk


# Each system runs only its own half of these two.
def _no_window() -> int:
    if sys.platform == "win32":  # pragma: no cover
        return subprocess.CREATE_NO_WINDOW
    else:  # pragma: no cover
        return 0


def _kill_all_of(pid: int) -> None:
    if sys.platform == "win32":  # pragma: no cover
        program = Path(os.environ["SYSTEMROOT"], "System32", "taskkill.exe")
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(  # noqa: S603  (our own words and a number)
                [program, "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=_KILL_SECONDS,
                check=False,
            )
    else:  # pragma: no cover
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
