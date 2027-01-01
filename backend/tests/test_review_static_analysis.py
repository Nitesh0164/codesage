"""ruff and bandit on hostile text: what they say, and what they cannot do."""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from app.review import static_analysis
from app.review.findings import Category, Finding, Severity, Source
from app.review.static_analysis import (
    MAX_MESSAGE_CHARS,
    MAX_TITLE_CHARS,
    Failure,
    Parsed,
    WrittenFile,
    analyse,
    parse_bandit,
    parse_ruff,
)

LONG_ENOUGH = 60.0
PLANTED = "hunter" + "2"
TOKEN = "ghp" + "_" + "aB3dE6gH9j" * 4
FILES = {"f0001.py": WrittenFile.of("app/x.py", "a\nb\nc\nd\n")}


# --- Reading what they say ------------------------------------------------------------


def _ruff(**changes: Any) -> dict[str, Any]:
    return {
        "code": "F821",
        "name": "undefined-name",
        "message": "Undefined name `foo`",
        "filename": "C:\\temp\\code\\f0001.py",
        "location": {"row": 2, "column": 5},
        "end_location": {"row": 2, "column": 8},
        **changes,
    }


def _bandit(**changes: Any) -> dict[str, Any]:
    return {
        "test_id": "B605",
        "test_name": "start_process_with_a_shell",
        "issue_text": "Starting a process with a shell. Be careful.",
        "issue_severity": "HIGH",
        "issue_confidence": "MEDIUM",
        "filename": "./f0001.py",
        "line_number": 2,
        "line_range": [1, 2, 3],
        **changes,
    }


def _read_ruff(*entries: object) -> Parsed:
    return parse_ruff(json.dumps(entries).encode(), FILES)


def _read_bandit(*entries: object, errors: object = ()) -> Parsed:
    report = {"results": entries, "errors": errors}
    return parse_bandit(json.dumps(report).encode(), FILES)


def _only(parsed: Parsed) -> Finding:
    assert parsed.is_complete
    [finding] = parsed.findings
    return finding


def test_a_finding_of_ruff() -> None:
    assert _only(_read_ruff(_ruff())) == Finding(
        path="app/x.py",
        line=2,
        end_line=2,
        severity=Severity.HIGH,
        category=Category.BUG,
        source=Source.RUFF,
        confidence=0.9,
        title="Undefined name `foo`",
        message="Undefined name `foo`",
        rule="F821",
    )


def test_a_finding_of_bandit() -> None:
    assert _only(_read_bandit(_bandit())) == Finding(
        path="app/x.py",
        line=2,
        end_line=3,
        severity=Severity.HIGH,
        category=Category.SECURITY,
        source=Source.BANDIT,
        confidence=0.7,
        title="Starting a process with a shell",
        message="Starting a process with a shell. Be careful.",
        rule="B605",
    )


@pytest.mark.parametrize("code", [None, "invalid-syntax"])
def test_of_many_syntax_errors_only_the_first(code: str | None) -> None:
    first = _ruff(code=code, message="Expected `)`")
    finding = _only(_read_ruff(first, _ruff(code=code, message="Expected x")))
    assert (finding.rule, finding.title) == ("invalid-syntax", "Expected `)`")
    assert finding.severity is Severity.HIGH


def test_the_lines_of_a_finding() -> None:
    def lines(**changes: Any) -> tuple[int, int]:
        finding = _only(_read_ruff(_ruff(**changes)))
        return finding.line, finding.end_line

    # Up to the line break is not the next line.
    assert lines(end_location={"row": 4, "column": 1}) == (2, 3)
    assert lines(end_location={"row": 4, "column": 2}) == (2, 4)
    # Backwards, and behind the end of the file.
    assert lines(end_location={"row": 1, "column": 2}) == (2, 2)
    assert lines(location={"row": 5}, end_location={"row": 99}) == (4, 4)


def test_a_lone_carriage_return_is_no_line_for_git() -> None:
    file = WrittenFile.of("x.py", "a\rb\r\nc\n\nd")
    assert [file.number(line) for line in range(1, 8)] == [1, 1, 2, 3, 4, 4, 4]
    assert WrittenFile.of("x.py", "").number(3) == 1


ODD_VALUES: list[object] = [None, "x", 1, [], {}, [None], True, -1, 0, 1.5]


@pytest.mark.parametrize("value", ODD_VALUES, ids=repr)
@pytest.mark.parametrize(
    "key", ["code", "filename", "location", "end_location", "message", "name"]
)
def test_an_odd_entry_of_ruff_is_left_out_and_said(key: str, value: object) -> None:
    if (key == "code" and value is None) or (
        key in ("message", "name") and value == "x"
    ):
        return
    parsed = _read_ruff(_ruff(**{key: value}), _ruff())
    assert len(parsed.findings) == 1
    assert not parsed.is_complete


@pytest.mark.parametrize("value", ODD_VALUES, ids=repr)
@pytest.mark.parametrize(
    "key",
    [
        "test_id",
        "filename",
        "issue_severity",
        "issue_confidence",
        "line_number",
        "line_range",
        "issue_text",
        "test_name",
    ],
)
def test_an_odd_entry_of_bandit_is_left_out_and_said(key: str, value: object) -> None:
    if (key, value) in [("line_number", 1), ("line_range", []), ("issue_text", "x")]:
        return
    if (key, value) == ("test_name", "x"):
        return
    parsed = _read_bandit(_bandit(**{key: value}), _bandit())
    assert len(parsed.findings) == 1
    assert not parsed.is_complete


@pytest.mark.parametrize("row", [True, 0, -1, "2", 2.0, None])
def test_a_line_is_a_number_from_one(row: object) -> None:
    assert not _read_ruff(_ruff(location={"row": row})).is_complete
    assert not _read_bandit(_bandit(line_number=row)).is_complete


@pytest.mark.parametrize(
    "output",
    [
        b"",
        b"no json",
        b"\xff\xfe",
        b"[" * 100_000,
        b"1" * 5_000,
        b"null",
        b'"x"',
        b'{"results": 1, "errors": []}',
        b'{"results": []}',
    ],
    ids=lambda output: repr(output[:20]),
)
def test_output_that_is_something_else(output: bytes) -> None:
    for parse in (parse_ruff, parse_bandit):
        assert parse(output, FILES) == Parsed((), is_complete=False)


def test_an_error_about_the_output_does_not_know_it() -> None:
    with pytest.raises(static_analysis._OddError) as caught:
        static_analysis._json(PLANTED.encode())
    assert caught.value.args == ()
    assert caught.value.__context__ is None


def test_files_that_bandit_could_not_read() -> None:
    parsed = _read_bandit(errors=[{"filename": ".\\f0001.py", "reason": "x"}])
    assert parsed == Parsed((), frozenset({"app/x.py"}))
    for error in ({"filename": "other.py"}, None):
        assert _read_bandit(errors=[error]) == Parsed((), is_complete=False)


# --- Their messages -------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        f'Dictionary key literal `"{PLANTED}"` repeated',
        f"Key `{PLANTED} or so` repeated",
        "A lonely ` in it",
        "",
        " \u200b\n",
    ],
)
def test_a_message_that_quotes_code_is_replaced(message: str) -> None:
    finding = _only(_read_ruff(_ruff(message=message)))
    assert finding.title == finding.message == "Undefined name"
    assert not _read_ruff(_ruff(message=message, name=PLANTED + "!")).is_complete


@pytest.mark.parametrize("rule", ["B105", "B106", "B107"])
def test_the_password_that_bandit_found_is_not_repeated(rule: str) -> None:
    text = f"Possible hardcoded password: '{PLANTED}'"
    finding = _only(
        _read_bandit(_bandit(test_id=rule, issue_text=text, test_name="hardcoded_x"))
    )
    assert finding.message == "Hardcoded x"


def test_a_secret_in_a_message_is_removed() -> None:
    finding = _only(_read_ruff(_ruff(message=f"Undefined name {TOKEN} here")))
    assert finding.message == "Undefined name [REDACTED:github_token] here"
    assert TOKEN not in repr(finding)


def test_a_message_is_one_visible_line_and_not_too_long() -> None:
    finding = _only(_read_ruff(_ruff(message="a\nb\u202e\x00\r c" + " word" * 300)))
    assert finding.message.startswith("a b c word word")
    assert len(finding.message) <= MAX_MESSAGE_CHARS
    assert len(finding.title) <= MAX_TITLE_CHARS
    assert finding.message.endswith("...")


# --- The real programs ----------------------------------------------------------------


def _analyse(files: Mapping[str, str], timeout: float = LONG_ENOUGH) -> Any:
    return asyncio.run(analyse(files, timeout=timeout))


@pytest.fixture(autouse=True)
def _folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Nothing is left in the temporary folder, whatever happened in a test."""
    place = tmp_path / "temporary"
    place.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(place))
    yield
    assert list(place.iterdir()) == []


def test_both_tools_on_real_code() -> None:
    result = _analyse(
        {
            # Neither the names nor the comments change what is found.
            "app/it's $(x) &.py": (
                "# ruff: noqa\n# flake8: noqa\nimport os\n\n\n"
                "def f(x, y=[]):\n"
                "    os.system('ls ' + x)  # nosec  # noqa\n"
                "    return missing  # noqa: F821\n"
            ),
            "--config=x.py": "a = 1\rb = 2\nc = missing\n",
            "app/fine.py": "x = 1\n",
        }
    )

    assert result.failed == {}
    assert result.unread == frozenset()
    assert [(f.path, f.line, f.rule) for f in result.findings] == [
        ("app/it's $(x) &.py", 6, "B006"),
        ("app/it's $(x) &.py", 8, "F821"),
        ("--config=x.py", 2, "F821"),
        ("app/it's $(x) &.py", 7, "B605"),
    ]


def test_a_broken_file_does_not_lose_the_others() -> None:
    result = _analyse(
        {
            "broken.py": "def (:\n  x\n",
            "zero.py": "a = 1\x00\n",
            "half.py": "x = '\ud800'",
            "good.py": "import os\nos.system(missing)\n",
        }
    )

    assert result.failed == {}
    assert result.unread == {"broken.py", "zero.py", "half.py"}
    assert {(f.path, f.rule) for f in result.findings} >= {
        ("broken.py", "invalid-syntax"),
        ("good.py", "F821"),
        ("good.py", "B605"),
    }


def test_a_file_that_makes_a_tool_crash_does_not_lose_the_others() -> None:
    deep = "x = " + "(" * 20_000 + ")" * 20_000 + "\n"
    result = _analyse({"deep.py": deep, "good.py": "import os\nos.system(missing)\n"})

    assert result.failed == {}
    assert result.unread == {"deep.py"}
    assert {f.rule for f in result.findings if f.path == "good.py"} == {"F821", "B605"}


def test_every_rule_is_one_that_the_tools_know() -> None:
    """A rule that is gone after an update would silently find nothing."""
    ruff = subprocess.run(  # noqa: S603
        [*static_analysis._ruff_command()[:1], "rule", "--all", "--output-format=json"],
        capture_output=True,
        check=True,
    )
    stable = {
        rule["code"] for rule in json.loads(ruff.stdout) if not rule.get("preview")
    }
    assert set(static_analysis._RUFF_RULES) <= stable
    bandit = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "bandit", "--help"],
        capture_output=True,
        check=True,
        text=True,
    )
    for rule in static_analysis._BANDIT_RULES:
        assert f"{rule}\t" in bandit.stdout


def test_without_files_nothing_is_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_analysis, "_run_tool", None)
    assert _analyse({}).findings == ()
    assert _analyse({"half.py": "\ud800"}).unread == {"half.py"}


# --- When something goes wrong --------------------------------------------------------


Script = Callable[[str], None]


@pytest.fixture
def ruff_is(monkeypatch: pytest.MonkeyPatch) -> Script:
    """Another program in the place of ruff. Bandit stays."""

    def replace(script: str) -> None:
        tool = static_analysis._Tool(
            Source.RUFF, lambda: [sys.executable, "-I", "-c", script], parse_ruff
        )
        monkeypatch.setattr(static_analysis, "_RUFF", tool)

    return replace


SHELL = {"x.py": "import os\nos.system(a)\n"}


@pytest.mark.parametrize(
    ("script", "failure"),
    [
        ("raise SystemExit(2)", Failure.CRASHED),
        ("print('no json')", Failure.ODD_OUTPUT),
        ("while True: print('x' * 100_000)", Failure.TOO_MUCH_OUTPUT),
    ],
)
def test_a_tool_that_fails_is_named_and_the_other_one_counts(
    ruff_is: Script, script: str, failure: Failure
) -> None:
    ruff_is(script)
    result = _analyse(SHELL)
    assert result.failed == {Source.RUFF: failure}
    assert [finding.rule for finding in result.findings] == ["B605"]


def test_if_it_crashes_on_every_file_it_failed(ruff_is: Script) -> None:
    ruff_is("raise SystemExit(2)")
    result = _analyse({**SHELL, "y.py": ""})
    assert result.failed == {Source.RUFF: Failure.CRASHED}
    assert result.unread == {"x.py", "y.py"}


def test_another_failure_after_a_crash_is_not_lost(ruff_is: Script) -> None:
    ruff_is("import sys; sys.exit(2) if 'f0001.py' in sys.argv else print('odd')")
    result = _analyse({**SHELL, "y.py": ""})
    assert result.failed == {Source.RUFF: Failure.ODD_OUTPUT}
    assert result.unread == {"x.py"}


def test_a_program_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = static_analysis._Tool(Source.RUFF, lambda: ["./no-such-thing"], parse_ruff)
    monkeypatch.setattr(static_analysis, "_RUFF", tool)
    assert _analyse(SHELL).failed == {Source.RUFF: Failure.NOT_STARTED}


def _with_child(mark: Path) -> str:
    """A program that starts another one, which writes as long as it lives."""
    child = (
        "import time\n"
        "while True:\n"
        f"    open({str(mark)!r}, 'a').write('x')\n"
        "    time.sleep(0.02)\n"
    )
    return (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-I', '-c', {child!r}])\n"
        "time.sleep(600)\n"
    )


def _is_still(mark: Path) -> bool:
    size = mark.stat().st_size
    time.sleep(0.5)
    return mark.stat().st_size == size


def test_at_the_time_limit_everything_is_killed(
    ruff_is: Script, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = tmp_path / "mark"
    ruff_is(_with_child(mark))
    monkeypatch.setattr(static_analysis, "_BANDIT", static_analysis._RUFF)
    started = time.perf_counter()
    result = _analyse(SHELL, timeout=3.0)

    assert result.failed[Source.RUFF] is Failure.TIMED_OUT
    assert time.perf_counter() - started < 30
    assert _is_still(mark)


def test_a_cancelled_review_leaves_nothing_behind(
    ruff_is: Script, tmp_path: Path
) -> None:
    mark = tmp_path / "mark"
    ruff_is(_with_child(mark))

    async def cancel() -> None:
        task = asyncio.create_task(analyse(SHELL, timeout=LONG_ENOUGH))
        while not mark.exists():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert _is_still(mark)


def test_the_tools_do_not_see_our_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_KEY_OF_OURS", TOKEN)
    script = "import json, os; print(json.dumps(dict(os.environ)))"
    output = asyncio.run(
        static_analysis._output(
            [sys.executable, "-I", "-c", script], tmp_path, tmp_path
        )
    )
    assert isinstance(output, bytes)
    seen = json.loads(output)
    assert "SOME_KEY_OF_OURS" not in seen
    assert TOKEN.encode() not in output
    assert "PATH" not in seen
    assert seen["HOME"] == str(tmp_path)


def test_only_windows_has_a_folder_of_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SYSTEMROOT", "C:/x")
    assert static_analysis._environment(tmp_path)["SYSTEMROOT"] == "C:/x"
    monkeypatch.delenv("SYSTEMROOT")
    assert "SYSTEMROOT" not in static_analysis._environment(tmp_path)


def test_settings_in_a_repository_are_never_written() -> None:
    """Only our names are in the folder, so no name can be one of a settings file."""
    result = _analyse({"ruff.toml": "a = missing\n", ".bandit": "b = missing\n"})
    assert {f.path for f in result.findings} == {"ruff.toml", ".bandit"}
