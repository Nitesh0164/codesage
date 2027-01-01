"""Which lines of a stranger's requirements.txt are passed on, and how."""

import pytest

from app.sandbox.requirements import MAX_FILE_CHARS, MAX_PACKAGES, read_requirements

HASH = f"--hash=sha256:{'0' * 64}"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("requests==2.32.3", "requests==2.32.3"),
        ("  requests == 2.32.3\t# why\r", "requests==2.32.3"),
        ("Zope.Interface_x==7.0.post1", "zope-interface-x==7.0.post1"),
        ("uvicorn[standard, x]==0.30.0", "uvicorn[standard,x]==0.30.0"),
        ("torch==2.3.0+cpu", "torch==2.3.0+cpu"),
        ("a==1!2.0", "a==1!2.0"),
    ],
)
def test_a_pinned_name_is_written_again(line: str, expected: str) -> None:
    found = read_requirements(f"{line}\n")
    assert (found.text, found.left_out) == (f"{expected}\n", 0)


@pytest.mark.parametrize(
    "line",
    [
        "requests",
        "requests>=2",
        "requests==2.*",
        "requests===2.0",
        "requests==2.0,!=2.1",
        "requests==2.0; python_version < '4'",
        "requests @ https://evil.test/x.whl",
        "https://evil.test/x.whl",
        "git+https://evil.test/x.git#egg=x",
        "file:///etc/passwd",
        "./local",
        "../x==1.0",
        "x/y==1.0",
        "C:\\x==1.0",
        "-e .",
        "-r other.txt",
        "-c other.txt",
        "--index-url https://evil.test/simple",
        "--extra-index-url=https://evil.test/simple",
        "--find-links https://evil.test",
        "--no-binary :all:",
        "--trusted-host evil.test",
        "--pre",
        "-x==1.0",
        "x==1.0 --config-settings=a=b",
        "x==1.0 --global-option=x",
        "x==1.0 --hash=md5:00",
        f"x==1.0 {HASH}0",
        "x==1.0 y==2.0",
        "x==${SECRET}",
        "${NAME}==1.0",
        "r\u0435quests==2.0",
        "x==\u0661.0",
        "x\u00a0==1.0",
        "x==1.0\x0b--pre",
        "x==1.0\x00",
        "[x]==1.0",
        f"{'x' * 101}==1.0",
        f"x=={'1' * 65}",
        "#x==1.0\u2028y",
    ],
)
def test_everything_else_is_left_out(line: str) -> None:
    found = read_requirements(f"{line}\nok==1.0\n")
    assert found.lines == ("ok==1.0",)
    assert found.left_out == (0 if line.startswith("#") else 1)


def test_hashes_are_kept_if_every_package_has_one() -> None:
    text = f"a==1.0 \\\n    {HASH} \\\r\n    {HASH}\nb==2.0 {HASH}\n"
    assert read_requirements(text).lines == (f"a==1.0 {HASH} {HASH}", f"b==2.0 {HASH}")
    # pip would refuse all of them because of the last one.
    assert read_requirements(f"{text}c==3.0").lines == ("a==1.0", "b==2.0", "c==3.0")


def test_what_the_image_has_is_not_replaced() -> None:
    found = read_requirements("pytest==3.0\nPluggy==0.1\nx==1.0")
    assert (found.lines, found.left_out) == (("x==1.0",), 0)


def test_the_first_of_two_versions_counts() -> None:
    found = read_requirements("a-b==1.0\nA_B==2.0")
    assert (found.lines, found.left_out) == (("a-b==1.0",), 1)


def test_there_is_an_end_to_it() -> None:
    many = "".join(f"p{number}==1.0\n" for number in range(MAX_PACKAGES + 3))
    found = read_requirements(many)
    assert (len(found.lines), found.left_out) == (MAX_PACKAGES, 3)
    assert read_requirements("#" * (MAX_FILE_CHARS + 1)).left_out == 1
    assert read_requirements("").text == ""
