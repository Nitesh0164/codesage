"""All of it in order, with a Docker that only pretends: which container gets what, one
repair, and the verdict."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.sandbox.engine import EngineProblem
from app.sandbox.execute import (
    MAX_EVIDENCE,
    Executed,
    Job,
    Judged,
    Reason,
    Sandbox,
    Verdict,
    clean,
    judge,
)
from app.sandbox.runner import End, Ran, Runner
from app.sandbox.specs import SandboxConfig
from app.testgen.generate import GeneratedTest, NoTest, NotGenerated
from support.sandbox import FakeEngine, Plan, generated

KEPT, CANDIDATE, DISCARDED = Verdict


def report(**outcomes: str) -> bytes:
    """``test_a="<failure .../>"``. The two tests of ``generated`` pass if not said."""
    inside = {"test_a": "", "test_b": "", **outcomes}
    cases = "".join(
        f'<testcase name="{name}">{text}</testcase>' for name, text in inside.items()
    )
    return f"<testsuites><testsuite>{cases}</testsuite></testsuites>".encode()


def failure(message: str, text: str = "") -> str:
    return f'<failure message="{message}">{text}</failure>'


PASSES = Plan(0, report())
UNMET = Plan(1, report(test_a=failure("assert 1 == 2", "E  assert 1 == 2")), b"said")
CRASH_IN_CODE = failure(
    "ZeroDivisionError: x", "/tests/t.py:3: in test_a\n/src/shop/prices.py:9: in total"
)
CRASH_IN_TEST = failure("TypeError: x", "/src/shop/x.py:1: in y\n/tests/t.py:3: in z")
CRASHED = Plan(1, report(test_a=CRASH_IN_CODE))
BROKEN = Plan(1, report(test_a=CRASH_IN_TEST))
MISSING = Plan(1, report(test_a=failure("FileNotFoundError: x")))


class Repairing:
    def __init__(self, answer: NoTest | None = None) -> None:
        self.answer = answer
        self.asked: list[tuple[GeneratedTest, str]] = []

    async def __call__(
        self, test: GeneratedTest, said: str
    ) -> GeneratedTest | NotGenerated:
        self.asked.append((test, said))
        if self.answer is not None:
            return NotGenerated(test.target, self.answer)
        return replace(test, code="better\n", repaired=True)


async def execute(
    tmp_path: Path,
    engine: FakeEngine,
    *,
    tests: tuple[GeneratedTest, ...] | None = None,
    repair: Repairing | None = None,
    requirements: str | None = None,
    allowed: int = 99,
    files: dict[str, str] | None = None,
) -> Executed:
    left = [allowed]

    async def may_execute(repository_id: int) -> bool:
        assert repository_id == 5
        left[0] -= 1
        return left[0] >= 0

    sandbox = Sandbox(
        Runner(engine, may_execute, poll_seconds=0.001),
        SandboxConfig(runtime="runc"),
        tmp_path,
    )
    job = Job(
        repository_id=5,
        run_id=7,
        files=files or {"shop/prices.py": "x = 1\n", ".env": "KEY=1"},
        requirements=requirements,
        tests=(generated(),) if tests is None else tests,
    )
    done = await sandbox.execute(job, repair or Repairing())
    # Nothing is left behind, in Docker and on the disk.
    assert engine.containers == {}
    assert list(tmp_path.iterdir()) == []
    return done


def verdicts(done: Executed) -> list[tuple[Verdict, Reason]]:
    return [(one.verdict, one.reason) for one in done.results]


async def test_a_test_that_passes_is_kept(tmp_path: Path) -> None:
    engine, repair = FakeEngine([PASSES]), Repairing()
    done = await execute(tmp_path, engine, repair=repair)
    assert done == Executed(
        (Judged(generated(), KEPT, Reason.PASSED),),
        files_left_out=1,
        packages_left_out=0,
    )
    assert repair.asked == []
    (spec,) = engine.specs
    assert spec.network == "none"
    assert spec.command[3:] == ("/src", "/tests/test_codesage_total_1.py")
    assert engine.seen == {
        "/src": {"shop/prices.py"},
        "/tests": {"test_codesage_total_1.py"},
    }
    assert engine.texts["test_codesage_total_1.py"] == "code\n"


async def test_packages_are_downloaded_once_and_then_only_read(tmp_path: Path) -> None:
    engine = FakeEngine([Plan(wheels=("x-1.0-py3-none-any.whl",)), PASSES, PASSES])
    done = await execute(
        tmp_path,
        engine,
        tests=(generated(1), generated(2)),
        requirements="x==1.0\n-e .\n",
    )
    assert verdicts(done) == [(KEPT, Reason.PASSED)] * 2
    assert done.packages_left_out == 1
    install, *tests = engine.specs
    assert install.network == "codesage_sandbox_egress"
    assert engine.texts["/in/requirements.txt"] == "x==1.0\n"
    for spec in tests:
        assert spec.command[-1] == "--packages"
        assert all(mount.read_only for mount in spec.mounts)
    assert engine.seen["/wheels"] == {"x-1.0-py3-none-any.whl"}
    # Each test sees its own file and not the one of another.
    assert engine.seen["/tests"] == {"test_codesage_total_2.py"}


@pytest.mark.parametrize(
    "plan",
    [Plan(1), Plan(never_ends=False, exit_code=137, out_of_memory=True)]
    + [Plan(0, wheels=("evil.tar.gz",))],
)
async def test_without_the_packages_no_test_runs(tmp_path: Path, plan: Plan) -> None:
    engine = FakeEngine([plan])
    done = await execute(tmp_path, engine, requirements="x==1.0")
    assert verdicts(done) == [(DISCARDED, Reason.PACKAGES_FAILED)]
    assert len(engine.specs) == 1


async def test_without_tests_nothing_runs(tmp_path: Path) -> None:
    engine = FakeEngine()
    done = await execute(tmp_path, engine, tests=(), requirements="x==1.0")
    assert (done.results, engine.asked) == ((), [])


# --- One repair, and then the verdict -------------------------------------------------


@pytest.mark.parametrize(
    ("first", "answer", "second", "verdict", "reason"),
    [
        (UNMET, None, PASSES, KEPT, Reason.PASSED),
        (BROKEN, None, PASSES, KEPT, Reason.PASSED),
        (UNMET, None, UNMET, CANDIDATE, Reason.EXPECTATION_NOT_MET),
        (BROKEN, None, UNMET, CANDIDATE, Reason.EXPECTATION_NOT_MET),
        (UNMET, None, CRASHED, CANDIDATE, Reason.CODE_CRASHED),
        (UNMET, None, BROKEN, DISCARDED, Reason.TEST_BROKEN),
        (UNMET, None, MISSING, DISCARDED, Reason.MISSING_IN_SANDBOX),
        (UNMET, None, Plan(5), DISCARDED, Reason.ODD_REPORT),
        # "The test is right, the function is wrong."
        (UNMET, NoTest.DECLINED, None, CANDIDATE, Reason.EXPECTATION_NOT_MET),
        (CRASHED, NoTest.DECLINED, None, CANDIDATE, Reason.CODE_CRASHED),
        (BROKEN, NoTest.DECLINED, None, DISCARDED, Reason.TEST_BROKEN),
        # Nobody has looked at it again.
        (UNMET, NoTest.NO_ROOM, None, DISCARDED, Reason.NOT_REPAIRED),
        (UNMET, NoTest.NO_ANSWER, None, DISCARDED, Reason.NOT_REPAIRED),
        (UNMET, NoTest.REJECTED, None, DISCARDED, Reason.NOT_REPAIRED),
        (UNMET, NoTest.SIMULATED, None, DISCARDED, Reason.NOT_REPAIRED),
    ],
)
async def test_one_repair_and_then_the_verdict(
    tmp_path: Path,
    first: Plan,
    answer: NoTest | None,
    second: Plan | None,
    verdict: Verdict,
    reason: Reason,
) -> None:
    engine = FakeEngine([first] if second is None else [first, second])
    repair = Repairing(answer)
    done = await execute(tmp_path, engine, repair=repair)
    assert verdicts(done) == [(verdict, reason)]
    assert len(repair.asked) == 1
    assert len(engine.specs) == (1 if second is None else 2)
    assert done.results[0].test.repaired is (second is not None)
    if second is not None:
        assert engine.texts["test_codesage_total_1.py"] == "better\n"
    if verdict is CANDIDATE:
        assert done.results[0].evidence[0].test == "test_a"
        assert done.results[0].evidence[0].text


async def test_the_repair_gets_what_pytest_said(tmp_path: Path) -> None:
    repair = Repairing()
    await execute(tmp_path, FakeEngine([UNMET, PASSES]), repair=repair)
    assert repair.asked == [(generated(), "said")]


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        (Plan(137, out_of_memory=True), Reason.OUT_OF_MEMORY),
        (Plan(70), Reason.PACKAGES_FAILED),
        (MISSING, Reason.MISSING_IN_SANDBOX),
        (Plan(0, b"<lies"), Reason.ODD_REPORT),
    ],
)
async def test_what_says_nothing_about_the_test_is_not_repaired(
    tmp_path: Path, plan: Plan, reason: Reason
) -> None:
    repair = Repairing()
    done = await execute(tmp_path, FakeEngine([plan]), repair=repair)
    assert verdicts(done) == [(DISCARDED, reason)]
    assert repair.asked == []


# --- When it is over ------------------------------------------------------------------


@pytest.mark.parametrize("allowed", [0, 1, 2])
async def test_an_approval_that_is_taken_back(tmp_path: Path, allowed: int) -> None:
    """It is asked for before every container: the packages, and each test."""
    engine = FakeEngine([Plan(), PASSES, PASSES, PASSES])
    tests = (generated(1), generated(2), generated(3))
    done = await execute(
        tmp_path, engine, tests=tests, requirements="x==1.0", allowed=allowed
    )
    assert len(engine.specs) == allowed
    kept = max(allowed - 1, 0)
    assert verdicts(done) == [(KEPT, Reason.PASSED)] * kept + [
        (DISCARDED, Reason.NOT_ALLOWED)
    ] * (3 - kept)


async def test_an_approval_that_is_taken_back_before_the_second_try(
    tmp_path: Path,
) -> None:
    engine = FakeEngine([UNMET, PASSES])
    done = await execute(
        tmp_path, engine, tests=(generated(1), generated(2)), allowed=1
    )
    assert verdicts(done) == [(DISCARDED, Reason.NOT_ALLOWED)] * 2


@pytest.mark.parametrize("requirements", [None, "x==1.0"])
async def test_without_docker_it_is_tried_once(
    tmp_path: Path, requirements: str | None
) -> None:
    engine = FakeEngine(errors={"create": EngineProblem.UNREACHABLE})
    done = await execute(
        tmp_path,
        engine,
        tests=(generated(1), generated(2)),
        requirements=requirements,
    )
    assert verdicts(done) == [(DISCARDED, Reason.ENGINE_FAILED)] * 2
    assert len(engine.specs) == 1


@pytest.mark.parametrize(
    "test",
    [
        generated(file_name="../test_codesage_x.py"),
        generated(file_name="conftest.py"),
        generated(path="caf\u00e9/prices.py", module="prices"),
        generated(path="secrets/prices.py", module="secrets.prices"),
    ],
)
async def test_what_cannot_be_in_the_sandbox(
    tmp_path: Path, test: GeneratedTest
) -> None:
    engine = FakeEngine()
    done = await execute(tmp_path, engine, tests=(test,))
    assert verdicts(done) == [(DISCARDED, Reason.NOT_RUNNABLE)]
    assert engine.asked == []


# --- How a run is read ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("exit_code", "stdout", "reason"),
    [
        (0, report(), Reason.PASSED),
        # The report and the exit code do not say the same.
        (1, report(), Reason.ODD_REPORT),
        (0, UNMET.stdout, Reason.ODD_REPORT),
        (2, UNMET.stdout, Reason.ODD_REPORT),
        # One test is missing, or there is one that nobody wrote.
        (0, b'<testsuite><testcase name="test_a"/></testsuite>', Reason.ODD_REPORT),
        (0, report(test_c=""), Reason.ODD_REPORT),
        (0, report(test_a="<skipped/>"), Reason.ODD_REPORT),
        (0, b"<testsuite/>", Reason.ODD_REPORT),
        (0, b"", Reason.ODD_REPORT),
        (1, report(test_a="<error/>"), Reason.TEST_BROKEN),
        # Could not be imported: then there is only the name of the file.
        (
            2,
            b'<testsuite><testcase name="test_x"><error/></testcase></testsuite>',
            Reason.TEST_BROKEN,
        ),
        (1, report(test_a=failure("AssertionError: x")), Reason.EXPECTATION_NOT_MET),
        (
            1,
            report(test_a=failure("Failed: DID NOT RAISE ValueError")),
            Reason.EXPECTATION_NOT_MET,
        ),
        (1, report(test_a=failure("Failed: async def functions")), Reason.TEST_BROKEN),
        (1, report(test_a=CRASH_IN_CODE), Reason.CODE_CRASHED),
        (1, report(test_a=CRASH_IN_TEST), Reason.TEST_BROKEN),
        (1, report(test_a=CRASH_IN_CODE, test_b=CRASH_IN_TEST), Reason.TEST_BROKEN),
        (
            1,
            report(test_a=CRASH_IN_CODE, test_b=failure("assert x")),
            Reason.CODE_CRASHED,
        ),
    ],
)
def test_judge(exit_code: int, stdout: bytes, reason: Reason) -> None:
    ran = Ran(End.FINISHED, exit_code, stdout)
    assert judge(ran, ("test_a", "test_b"))[0] is reason


IN_CODE = "/tests/t.py:3: in test_a\n    total()\n/src/shop/prices.py:9: in total\n"
CAUGHT = "\n\nDuring handling of the above exception, another exception occurred:\n"


@pytest.mark.parametrize(
    "error",
    [
        "FileNotFoundError: [Errno 2] No such file or directory: 'rates.json'",
        "NotADirectoryError: [Errno 20] Not a directory: 'x'",
        "ModuleNotFoundError: No module named 'shop.tax'",
        "ImportError: cannot import name 'tax' from 'shop'",
        "importlib.metadata.PackageNotFoundError: No package metadata was found",
        "zoneinfo._common.ZoneInfoNotFoundError: 'No time zone found'",
        "jinja2.exceptions.TemplateNotFound: mail.html",
        "socket.gaierror: [Errno -3] Temporary failure in name resolution",
        "ConnectionRefusedError: [Errno 111] Connection refused",
        "requests.exceptions.ConnectionError: x",
        "httpx.ConnectError: [Errno -2] Name or service not known",
        "OSError: [Errno 101] Network is unreachable",
        "OSError: [Errno 30] Read-only file system: '/src/x'",
        "PermissionError: [Errno 13] Permission denied: '/var/x'",
        "ModuleNotFoundError",
    ],
)
def test_what_the_sandbox_does_not_have(error: str) -> None:
    """As pytest writes it: a failure, an error of a fixture, a file that cannot be
    imported, and an error that the code caught before it failed."""
    shown = f"{IN_CODE}E   {error}"
    for text in (
        failure(error, shown),
        failure(error),
        failure(f"{error}&#10;and more", "x" * 9_000),
        failure("KeyError: 'x'", f"{shown}{CAUGHT}{IN_CODE}E   KeyError: 'x'"),
        f'<error message="failed on setup with &quot;{error}&quot;">{shown}</error>',
        f'<error message="collection failure">Traceback:\n{shown}</error>',
    ):
        assert said_of(report(test_a=text)) is Reason.MISSING_IN_SANDBOX


@pytest.mark.parametrize("other", [failure("assert 1 == 2"), CRASH_IN_CODE])
def test_one_such_test_makes_its_file_doubtful(other: str) -> None:
    missing = failure("FileNotFoundError: x")
    assert said_of(report(test_a=other, test_b=missing)) is Reason.MISSING_IN_SANDBOX


WORD = "FileNotFoundError: x"


@pytest.mark.parametrize(
    ("message", "text"),
    [
        (f"ValueError: {WORD}", f"E   ValueError: {WORD}"),
        # Every line of a message, also one that imitates pytest.
        (f"ValueError: a&#10;{WORD}", f"E   ValueError: a\nE   {WORD}"),
        (
            f"ValueError: a&#10;&#10;E   {WORD}",
            f"E   ValueError: a\nE   \nE   E   {WORD}",
        ),
        ("ValueError: a", f"E   ValueError: a\nE   b&#13;c&#13;E   {WORD}"),
        ("ValueError: a", f"E   ValueError: a\nE   b\rc\rE   {WORD}"),
        # A line of the code, and what is no name of an error.
        ("ValueError: a", f"    E   {WORD}\nE   ValueError: a"),
        ("ValueError: a", f"{WORD}\nE   ValueError: a"),
        ("shop.MyFileNotFoundError: a", "E   shop.MyFileNotFoundError: a"),
        ("OSError: [Errno 5] x", "E   OSError: [Errno 5] x"),
        ("OSError: x [Errno 30]", "E   OSError: x [Errno 30]"),
    ],
)
def test_the_word_alone_hides_no_regression(message: str, text: str) -> None:
    for before in ("", "x\n"):
        crashed = failure(message, f"{IN_CODE}{before}{text}")
        assert said_of(report(test_a=crashed)) is Reason.CODE_CRASHED


@pytest.mark.parametrize(
    "message",
    [
        f"AssertionError: {WORD}",
        f"assert '{WORD}' == 'x'",
        "Failed: DID NOT RAISE FileNotFoundError",
        f"AssertionError: Regex pattern did not match.&#10;{WORD}",
    ],
)
def test_an_expectation_about_such_an_error_is_one(message: str) -> None:
    unmet = failure(message, f"{IN_CODE}E   {message}")
    assert said_of(report(test_a=unmet)) is Reason.EXPECTATION_NOT_MET


def said_of(stdout: bytes) -> Reason:
    return judge(Ran(End.FINISHED, 1, stdout), ("test_a", "test_b"))[0]


@pytest.mark.parametrize("end", [end for end in End if end is not End.FINISHED])
def test_every_other_end_has_a_reason(end: End) -> None:
    assert judge(Ran(end), ("test_a",)) == (Reason(end.value), ())


def test_evidence_has_no_secrets_and_an_end() -> None:
    planted: Any = "gh" + "p_" + "xQ7wR2kLm9Tz" * 3
    shown = clean(f"\x1b[31mE  \u202eassert '{planted}' == ''\x00")
    assert planted not in shown
    assert shown.startswith("E  assert '[REDACTED:")
    assert len(clean("some words\n" * 1_000)) == MAX_EVIDENCE + 3
