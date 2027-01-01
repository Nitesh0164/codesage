"""What is in ``sandbox-image/``. ``run_tests.py`` really runs here, on this machine and
with a test written in this file: no image, and no code of a repository."""

import importlib.util
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from app.sandbox import execute, specs
from app.sandbox.junit import Outcome, read_report

ROOT = Path(__file__).resolve().parents[2]
IMAGE = ROOT / "sandbox-image"


@pytest.fixture
def program(tmp_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("run_tests", IMAGE / "run_tests.py")
    assert spec is not None
    assert spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    work = tmp_path / "work"
    work.mkdir()
    module.SITE = str(work / "site")
    module.REPORT = str(work / "report.xml")
    module.SETTINGS = str(IMAGE / "pytest.ini")
    return module


def write(tmp_path: Path, code: str) -> list[str]:
    source, tests = tmp_path / "source", tmp_path / "tests"
    (source / "shop").mkdir(parents=True)
    (source / "shop" / "prices.py").write_text("def total(x):\n    return 10 / x\n")
    tests.mkdir()
    (tests / "test_codesage_x.py").write_text(code)
    return [str(source), str(tests / "test_codesage_x.py")]


CODE = """\
from shop.prices import total


def test_good():
    assert total(5) == 2


def test_bad():
    print("printed")
    assert total(5) == 3


def test_crash():
    total(0)
"""


def test_it_runs_pytest_and_prints_only_the_report(
    program: Any, tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    assert program.main(write(tmp_path, CODE)) == 1
    printed = capfdbinary.readouterr()
    cases = read_report(printed.out)
    assert cases is not None
    assert [(case.name, case.outcome) for case in cases] == [
        ("test_good", Outcome.PASSED),
        ("test_bad", Outcome.FAILED),
        ("test_crash", Outcome.FAILED),
    ]
    assert execute._why(cases[1]) is execute.Reason.EXPECTATION_NOT_MET
    # Where it happened is the last place. In the container it begins with /src/.
    assert "prices.py:2: in total" in cases[2].text.splitlines()[-4]
    # What people read is somewhere else.
    assert b"2 failed, 1 passed" in printed.err
    assert list(tmp_path.glob("source/**/__pycache__")) == []


def test_a_test_that_passes(
    program: Any, tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    code = CODE[: CODE.index("def test_bad")]
    assert program.main(write(tmp_path, code)) == 0
    assert read_report(capfdbinary.readouterr().out)


def test_settings_and_plugins_of_the_repository_do_not_count(
    program: Any, tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    arguments = write(tmp_path, "def test_good():\n    pass\n")
    for folder in (tmp_path / "source", tmp_path):
        (folder / "pytest.ini").write_text("[pytest]\naddopts = --nonsense\n")
        (folder / "conftest.py").write_text("raise RuntimeError\n")
    assert program.main(arguments) == 0
    capfdbinary.readouterr()


def test_without_packages_there_is_no_test(
    program: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[list[str], dict[str, str]]] = []

    def run(command: list[str], extra: dict[str, str]) -> int:
        asked.append((command, extra))
        return 1

    monkeypatch.setattr(program, "_run", run)
    assert program.main(["/src", "/tests/x.py", "--packages"]) == 70
    ((command, extra),) = asked
    # No index: only what was downloaded.
    assert {"--no-index", "--only-binary=:all:", "--isolated"} <= set(command)
    assert command[command.index("--find-links") + 1] == "/wheels"
    assert command[command.index("--requirement") + 1] == "/in/requirements.txt"
    assert Path(extra["TMPDIR"]).is_dir()


def test_without_a_report(program: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(program, "_run", lambda command, extra: 0)
    assert program.main(["/src", "/tests/x.py", "--packages"]) == 71
    report = Path(program.REPORT)
    report.mkdir()
    assert program.read_report() is None
    report.rmdir()
    report.write_bytes(b"x" * (program.MAX_REPORT_BYTES + 1))
    assert program.read_report() is None
    report.write_bytes(b"x")
    assert program.read_report() == b"x"


def test_the_packages_are_those_of_our_own_lock_file() -> None:
    lock = tomllib.loads((ROOT / "backend" / "uv.lock").read_text("utf-8"))
    known = {
        f"{one['name']}=={one['version']} --hash={wheel['hash']}"
        for one in lock["package"]
        for wheel in one.get("wheels", [])
        if wheel["url"].endswith("-none-any.whl")
    }
    text = (IMAGE / "requirements.txt").read_text("utf-8")
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    assert set(lines) <= known
    # Everything pytest needs on Linux.
    names = {line.partition("==")[0] for line in lines}
    (pytest_itself,) = [one for one in lock["package"] if one["name"] == "pytest"]
    needed = {
        one["name"] for one in pytest_itself["dependencies"] if "marker" not in one
    }
    assert names == needed | {"pytest"}


def instructions(name: str) -> list[str]:
    text = (ROOT / name / "Dockerfile").read_text("utf-8")
    joined = re.sub(r"\\\n", " ", text)
    return [line for line in joined.splitlines() if line and not line.startswith("#")]


def test_the_image() -> None:
    lines = instructions("sandbox-image")
    assert re.fullmatch(r"FROM python:3\.11-slim@sha256:[0-9a-f]{64}", lines[0])
    assert f"USER {specs.USER}" in lines
    # After that nothing is installed or copied any more.
    after = lines[lines.index(f"USER {specs.USER}") + 1 :]
    assert [line.split()[0] for line in after] == ["WORKDIR", "CMD"]
    (run,) = [line for line in lines if line.startswith("RUN")]
    assert "--require-hashes" in run
    assert "--only-binary=:all:" in run
    for folder in ("/in", "/src", "/tests", "/wheels", "/work"):
        assert folder in run.split()


def test_the_program_and_the_application_mean_the_same(program: Any) -> None:
    assert program.PACKAGES_FAILED == execute._PACKAGES_FAILED
