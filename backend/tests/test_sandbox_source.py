"""The folder the sandbox sees: only what was selected, and nothing that is secret."""

import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.sandbox import source
from app.sandbox.source import (
    PREFIX,
    are_wheels,
    folders,
    remove_old_folders,
    write_file,
    write_source,
)


def files_in(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_the_files_are_written_as_they_are(tmp_path: Path) -> None:
    files = {"shop/prices.py": "x = '\u20ac'\r\n", "shop/__init__.py": ""}
    assert write_source(tmp_path, files) == 0
    assert files_in(tmp_path) == set(files)
    written = (tmp_path / "shop" / "prices.py").read_bytes()
    assert written == files["shop/prices.py"].encode()


@pytest.mark.parametrize(
    "path",
    [
        ".git/config",
        "a/.git/hooks/post-checkout",
        ".env",
        ".env.local",
        "config/.env",
        "deploy/server.pem",
        "id_rsa",
        "secrets.py",
        "app/secrets/x.py",
        "credentials.json",
        ".github/workflows/ci.yml",
        "../out.py",
        "a/../../out.py",
        "/etc/passwd",
        "C:/x.py",
        "a\\b.py",
        "a//b.py",
        "a:b.py",
        "con.py",
        "a/NUL",
        "a/com1.txt",
        "end.",
        " x.py",
        "x\n.py",
        "caf\u00e9.py",
        "a/" * 100 + "x.py",
        "",
    ],
)
def test_what_is_secret_or_odd_is_left_out(tmp_path: Path, path: str) -> None:
    folder = tmp_path / "source"
    folder.mkdir()
    assert write_source(folder, {path: "x", "ok.py": "y"}) == 1
    assert files_in(tmp_path) == {"source/ok.py"}


def test_two_names_for_one_place(tmp_path: Path) -> None:
    files = {"a/b.py": "1", "A/B.py": "2", "x": "3", "x/y.py": "4", "p/q/r": "5"}
    files |= {"P/Q": "6"}
    assert write_source(tmp_path, files) == 3
    # In the order of the names: capitals come first.
    assert files_in(tmp_path) == {"A/B.py", "P/Q", "x"}


def test_a_folder_that_a_later_file_is_called_like(tmp_path: Path) -> None:
    assert write_source(tmp_path, {"A/b.py": "1", "a": "2"}) == 1
    assert files_in(tmp_path) == {"A/b.py"}


def test_there_is_a_limit(tmp_path: Path) -> None:
    with patch.object(source, "MAX_BYTES", 10):
        files = {"a.py": "x" * 8, "b.py": "x" * 3, "c.py": "xx"}
        assert write_source(tmp_path, files) == 1
    assert files_in(tmp_path) == {"a.py", "c.py"}
    with patch.object(source, "MAX_FILES", 1):
        assert write_source(tmp_path, {"d.py": "", "e.py": ""}) == 1


def test_nothing_is_written_over(tmp_path: Path) -> None:
    write_file(tmp_path, "a.py", b"1")
    with pytest.raises(FileExistsError):
        write_file(tmp_path, "a.py", b"2")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such rights")
def test_the_user_in_the_container_can_read_it(tmp_path: Path) -> None:
    before = os.umask(0o077)
    try:
        with folders(tmp_path) as made:
            write_source(made.source, {"a/b/c.py": ""})

            def mode(path: Path) -> int:
                return stat.S_IMODE(path.stat().st_mode)

            # Closed for everybody else on this machine.
            assert mode(made.source.parent) == 0o700
            assert mode(made.source / "a" / "b" / "c.py") == 0o644
            open_ones = (made.source, made.source / "a", made.source / "a" / "b")
            assert {mode(path) for path in open_ones} == {0o755}
            assert mode(made.wheels) == 0o777
    finally:
        os.umask(before)


def test_the_folders_are_gone_afterwards(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), folders(tmp_path) as made:
        write_source(made.source, {"a.py": ""})
        assert made.wheels.is_dir()
        raise RuntimeError
    assert list(tmp_path.iterdir()) == []


def test_old_folders_are_removed_and_only_ours(tmp_path: Path) -> None:
    names = (f"{PREFIX}old", f"{PREFIX}new", "somebody")
    for name in names:
        (tmp_path / name).mkdir()
        (tmp_path / name / "x").write_text("")
    (tmp_path / f"{PREFIX}file").write_text("")
    for name in (f"{PREFIX}old", "somebody", f"{PREFIX}file"):
        os.utime(tmp_path / name, (1, 1))
    assert remove_old_folders(tmp_path, older_than_seconds=60) == 1
    assert {path.name for path in tmp_path.iterdir()} == {
        f"{PREFIX}new",
        f"{PREFIX}file",
        "somebody",
    }


def test_only_wheels_are_accepted(tmp_path: Path) -> None:
    assert are_wheels(tmp_path)
    (tmp_path / "x-1.0-py3-none-any.whl").write_bytes(b"12345")
    assert are_wheels(tmp_path)
    with patch.object(source, "MAX_WHEEL_BYTES", 4):
        assert not are_wheels(tmp_path)
    with patch.object(source, "MAX_WHEELS", 0):
        assert not are_wheels(tmp_path)
    (tmp_path / "x-1.0.tar.gz").write_bytes(b"")
    assert not are_wheels(tmp_path)


def test_a_folder_is_no_wheel(tmp_path: Path) -> None:
    (tmp_path / "x.whl").mkdir()
    assert not are_wheels(tmp_path)
