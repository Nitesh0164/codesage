"""Runs the generated tests of one review, and says what to do with each of them.

    packages   once, if the repository names any
    run        one container for each test file: one that hangs spoils no other one
    repair     if it fails, once (``testgen.generate``)
    run again
    verdict    kept                   every test in the file passes
               regression_candidate   it fails, and it looks as if the CODE is wrong
               discarded              everything else

**When does the code look wrong?** An expectation was not met (``assert``, or an error
that should have been raised), or the code of the repository itself has crashed. A test
that could not even be set up, or that made a mistake of its own, says nothing. And the
model had its one try to correct the test: it changed it and it still fails, or it said
that the test is right.

**The sandbox does not have everything.** It gets the files a test needs to be imported,
and has no network. A failure because of that says nothing about the code, and a repair
could not help: ``missing_in_sandbox``. If one test of a file fails like that, the whole
file is discarded. A false alarm costs more than one that is missing.

Nothing in here is proof (see ``app.sandbox``). A candidate is for a person to look at.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from app.review.redaction import redact
from app.sandbox.junit import CaseResult, Outcome, read_report
from app.sandbox.requirements import read_requirements
from app.sandbox.runner import End, Ran, Runner, new_name
from app.sandbox.source import (
    Folders,
    are_wheels,
    folders,
    is_allowed,
    write_file,
    write_source,
)
from app.sandbox.specs import SandboxConfig, import_root, install_spec, test_spec
from app.testgen.generate import GeneratedTest, NoTest, NotGenerated

MAX_EVIDENCE = 1_500
_TEST_FILE = re.compile(r"test_codesage_[a-z0-9_]{1,80}\.py")


class Verdict(StrEnum):
    KEPT = "kept"
    REGRESSION_CANDIDATE = "regression_candidate"
    DISCARDED = "discarded"


class Reason(StrEnum):
    PASSED = "passed"
    EXPECTATION_NOT_MET = "expectation_not_met"
    CODE_CRASHED = "code_crashed"
    # An import, a fixture, a wrong call.
    TEST_BROKEN = "test_broken"
    # A file, a package or the network that is there in reality.
    MISSING_IN_SANDBOX = "missing_in_sandbox"
    TIMED_OUT = "timed_out"
    OUT_OF_MEMORY = "out_of_memory"
    # Not one that fits to the test file.
    ODD_REPORT = "odd_report"
    PACKAGES_FAILED = "packages_failed"
    # Its file cannot be put into the sandbox.
    NOT_RUNNABLE = "not_runnable"
    # It failed, and there was no second version of it.
    NOT_REPAIRED = "not_repaired"
    NOT_ALLOWED = "not_allowed"
    ENGINE_FAILED = "engine_failed"


_LOOKS_WRONG = frozenset({Reason.EXPECTATION_NOT_MET, Reason.CODE_CRASHED})
_WORTH_A_REPAIR = _LOOKS_WRONG | {Reason.TEST_BROKEN}
# The next container would end in the same way.
_ALL_OVER = frozenset({Reason.NOT_ALLOWED, Reason.ENGINE_FAILED})


@dataclass(frozen=True)
class Evidence:
    test: str
    # What pytest says, without secrets. May quote the code: purged like it.
    text: str = field(repr=False)


@dataclass(frozen=True)
class Judged:
    # The repaired one, if there is one.
    test: GeneratedTest
    verdict: Verdict
    reason: Reason
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True)
class Job:
    repository_id: int
    run_id: int
    # Text by path: what was selected, at the reviewed commit. NOT redacted.
    files: Mapping[str, str] = field(repr=False)
    # The text of requirements.txt, if there is one.
    requirements: str | None = field(repr=False)
    tests: tuple[GeneratedTest, ...]


@dataclass(frozen=True)
class Executed:
    # One for each test, in the same order.
    results: tuple[Judged, ...]
    files_left_out: int
    packages_left_out: int


# ``TestWriter.repair``: the test, and what pytest said.
Repair = Callable[[GeneratedTest, str], Awaitable[GeneratedTest | NotGenerated]]


class Sandbox:
    def __init__(self, runner: Runner, config: SandboxConfig, work_root: Path) -> None:
        self._runner = runner
        self._config = config
        self._work_root = work_root

    async def execute(self, job: Job, repair: Repair) -> Executed:
        wanted = read_requirements(job.requirements or "")
        with folders(self._work_root) as made:
            left_out = await asyncio.to_thread(write_source, made.source, job.files)
            packages: tuple[Path, Path] | None = None
            failed: Reason | None = None
            if wanted.lines and job.tests:
                write_file(made.input, "requirements.txt", wanted.text.encode("ascii"))
                packages = (made.input / "requirements.txt", made.wheels)
                failed = await self._download(job, packages)
            results: list[Judged] = []
            for test in job.tests:
                if failed is None:
                    one = await self._judge(job, made, packages, test, repair)
                    failed = one.reason if one.reason in _ALL_OVER else None
                else:
                    one = Judged(test, Verdict.DISCARDED, failed)
                results.append(one)
        return Executed(tuple(results), left_out, wanted.left_out)

    async def _download(self, job: Job, packages: tuple[Path, Path]) -> Reason | None:
        requirements, wheels = packages
        spec = install_spec(
            self._config,
            name=new_name("install"),
            run_id=job.run_id,
            requirements=requirements,
            wheels=wheels,
        )
        ran = await self._runner.run(spec, job.repository_id)
        if ran.end is End.NOT_ALLOWED:
            return Reason.NOT_ALLOWED
        if ran.end is End.ENGINE_FAILED:
            return Reason.ENGINE_FAILED
        if ran.exit_code != 0 or not await asyncio.to_thread(are_wheels, wheels):
            return Reason.PACKAGES_FAILED
        return None

    async def _judge(
        self,
        job: Job,
        made: Folders,
        packages: tuple[Path, Path] | None,
        test: GeneratedTest,
        repair: Repair,
    ) -> Judged:
        reason, evidence, said = await self._run(job, made, packages, test)
        if reason not in _WORTH_A_REPAIR:
            verdict = Verdict.KEPT if reason is Reason.PASSED else Verdict.DISCARDED
            return Judged(test, verdict, reason, evidence)
        better = await repair(test, said)
        if isinstance(better, GeneratedTest):
            test = better
            reason, evidence, _ = await self._run(job, made, packages, test)
        elif better.reason is not NoTest.DECLINED:
            # Nobody has looked at the test a second time.
            return Judged(test, Verdict.DISCARDED, Reason.NOT_REPAIRED, evidence)
        # Declined: "the test is right and the function is wrong".
        if reason is Reason.PASSED:
            return Judged(test, Verdict.KEPT, reason)
        if reason in _LOOKS_WRONG:
            return Judged(test, Verdict.REGRESSION_CANDIDATE, reason, evidence)
        return Judged(test, Verdict.DISCARDED, reason, evidence)

    async def _run(
        self,
        job: Job,
        made: Folders,
        packages: tuple[Path, Path] | None,
        test: GeneratedTest,
    ) -> tuple[Reason, tuple[Evidence, ...], str]:
        """And what pytest said, for the repair."""
        target = test.target
        if _TEST_FILE.fullmatch(test.file_name) is None or not is_allowed(target.path):
            return Reason.NOT_RUNNABLE, (), ""
        # A folder for each one: the second version must not meet the first one.
        place = made.tests / new_name("test")
        place.mkdir()
        place.chmod(0o755)
        write_file(place, test.file_name, test.code.encode("utf-8"))
        spec = test_spec(
            self._config,
            name=place.name,
            run_id=job.run_id,
            source=made.source,
            import_root=import_root(target.path, target.module),
            tests=place,
            test_file=test.file_name,
            packages=packages,
        )
        ran = await self._runner.run(spec, job.repository_id)
        reason, cases = judge(ran, test.tests)
        evidence = tuple(
            Evidence(case.name, clean(f"{case.message}\n{case.text}"))
            for case in cases
            if case.outcome is not Outcome.PASSED
        )
        return reason, evidence, ran.stderr.decode("utf-8", "replace")


_ENDS = {
    End.TIMED_OUT: Reason.TIMED_OUT,
    End.OUT_OF_MEMORY: Reason.OUT_OF_MEMORY,
    End.NOT_ALLOWED: Reason.NOT_ALLOWED,
    End.ENGINE_FAILED: Reason.ENGINE_FAILED,
}
# The codes of `sandbox-image/run_tests.py`; 0 and 1 are those of pytest.
_PACKAGES_FAILED = 70


def judge(ran: Ran, tests: Sequence[str]) -> tuple[Reason, tuple[CaseResult, ...]]:
    """One run. ``tests``: the names of the tests in the file."""
    if ran.end is not End.FINISHED:
        return _ENDS[ran.end], ()
    if ran.exit_code == _PACKAGES_FAILED:
        return Reason.PACKAGES_FAILED, ()
    # pytest writes none of these. Of one in the message of an error the parser would
    # make a new line, and that line would look like one of pytest.
    cases = read_report(ran.stdout.replace(b"\r", b""))
    if not cases:
        return Reason.ODD_REPORT, ()
    outcomes = {case.outcome for case in cases}
    if Outcome.ERROR in outcomes:
        if _is_something_missing(cases):
            return Reason.MISSING_IN_SANDBOX, cases
        # Also if the file could not be imported. Then its name is not one of a test.
        return Reason.TEST_BROKEN, cases
    if {case.name for case in cases} != set(tests) or Outcome.SKIPPED in outcomes:
        return Reason.ODD_REPORT, ()
    if outcomes == {Outcome.PASSED}:
        # Both have to say so.
        return (Reason.PASSED if ran.exit_code == 0 else Reason.ODD_REPORT), cases
    if ran.exit_code != 1:
        return Reason.ODD_REPORT, ()
    if _is_something_missing(cases):
        return Reason.MISSING_IN_SANDBOX, cases
    reasons = {_why(case) for case in cases if case.outcome is Outcome.FAILED}
    # One test that is broken itself makes the whole file doubtful.
    for reason in (Reason.TEST_BROKEN, Reason.CODE_CRASHED):
        if reason in reasons:
            return reason, cases
    return Reason.EXPECTATION_NOT_MET, cases


# How pytest shows an error. All lines of its message begin with "E", so only the first
# of them, after a line that does not, names the kind of the error. What a message says
# about itself ("ValueError: FileNotFoundError: ...") does not count.
_ERROR = re.compile(r"E   (?:\w+\.)*(?P<kind>[A-Za-z_]\w*)(?:: (?P<message>.*))?")
_MISSING = frozenset(
    {
        "FileNotFoundError",
        "NotADirectoryError",
        "ImportError",
        "ModuleNotFoundError",
        "PackageNotFoundError",
        # Data of the system or of a package.
        "ZoneInfoNotFoundError",
        "TemplateNotFound",
        "TemplateDoesNotExist",
        # No network: of Python, requests, urllib3, httpx and aiohttp.
        "gaierror",
        "ConnectionError",
        "ConnectionRefusedError",
        "URLError",
        "MaxRetryError",
        "NewConnectionError",
        "NameResolutionError",
        "ConnectError",
        "ClientConnectorError",
        "ClientConnectorDNSError",
    }
)
# These two are raised for many reasons. Here: not allowed, no space, a folder that can
# only be read, no network.
_BY_NUMBER = frozenset({"OSError", "PermissionError"})
_NUMBER = re.compile(r"\[Errno (?:1|13|28|30|101|113)\]")


def _is_something_missing(cases: Sequence[CaseResult]) -> bool:
    """Also if the code has caught that error and then failed because of it: pytest
    shows both."""
    for case in cases:
        before = ""
        # The message begins with the kind too, and a long text may be cut before it.
        message = case.message.split("\n")[0]
        for line in (f"E   {message}", "", *case.text.split("\n")):
            error = None if before.startswith("E") else _ERROR.fullmatch(line)
            before = line
            if error is None:
                continue
            kind, said = error["kind"], error["message"] or ""
            if kind in _MISSING or (kind in _BY_NUMBER and _NUMBER.match(said)):
                return True
    return False


_EXPECTATION = re.compile(r"assert |AssertionError\b|Failed: DID NOT (?:RAISE|WARN)")
# With `--tb=short`: "/src/shop/prices.py:11: in total". The last one is where it
# happened.
_PLACE = re.compile(r"^(/\S[^\n:]*):\d+: in ", re.MULTILINE)


def _why(case: CaseResult) -> Reason:
    if _EXPECTATION.match(case.message):
        return Reason.EXPECTATION_NOT_MET
    places = _PLACE.findall(case.text)
    if places and places[-1].startswith("/src/"):
        return Reason.CODE_CRASHED
    return Reason.TEST_BROKEN


_UNSEEN = re.compile(
    "\x1b\\[[0-9;?]*[A-Za-z]"
    "|[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff"
    "\ud800-\udfff]"
)


def clean(text: str) -> str:
    """To be shown to people. First without secrets, then cut."""
    plain = redact(_UNSEEN.sub("", text), is_python=False).text.strip()
    return plain if len(plain) <= MAX_EVIDENCE else plain[:MAX_EVIDENCE] + "..."
