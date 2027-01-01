"""The shell scripts of ``infra/``, really run, with stand-ins for ``iptables`` and
``docker``. gpg is the real one."""

import os
import re
import runpy
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra"


def _sh() -> str | None:
    found = shutil.which("sh")
    git = shutil.which("git")
    if found is None and git is not None:
        # Git for Windows brings one and does not put it on the path.
        found = shutil.which("sh", path=str(Path(git).parents[1] / "bin"))
    return found


SH = _sh()
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")


class Machine:
    """A folder of stand-ins that is found before the real programs."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.bin = folder / "bin"
        self.bin.mkdir()

    def program(self, name: str, text: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{text}", encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def run(
        self, script: str, *arguments: str, **environment: str
    ) -> subprocess.CompletedProcess[str]:
        assert SH is not None
        # The stand-ins first. Set by the shell itself, in its own way to write a path.
        start = 'PATH="$(cd "$0" && pwd):$PATH"; export PATH; exec sh "$@"'
        return subprocess.run(  # noqa: S603
            [SH, "-c", start, self.bin.as_posix(), (INFRA / script).as_posix()]
            + list(arguments),
            env={**os.environ, "RULES": self.folder.as_posix(), **environment},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


# --- The firewall --------------------------------------------------------------------

# One file for each chain, one line for each rule. Knows what the script uses.
IPTABLES = r"""
[ "$1" = -w ] || exit 9
what=$2; chain=$3; shift 3; file="$RULES/$chain"
case "$what" in
-S) echo "-N $chain"; cat "$file" ;;
-I) place=$1; shift
    { head -n $((place - 1)) "$file"; echo "-A $chain $*"
      tail -n +"$place" "$file"; } >"$file.new"
    cat "$file.new" >"$file" ;;
-D) n=$(grep -nxF -e "-A $chain $*" "$file" | head -n 1 | cut -d: -f1)
    [ -n "$n" ] || exit 1
    sed "${n}d" "$file" >"$file.new"; cat "$file.new" >"$file" ;;
*) exit 9 ;;
esac
"""
METADATA = "-A DOCKER-USER -d 169.254.169.254/32 -p tcp -m tcp --dport 80 -j DROP"
ANSWERS = (
    "-A DOCKER-USER -s 172.30.240.2/32 -m conntrack "
    "--ctstate RELATED,ESTABLISHED -j RETURN"
)
SANDBOX = "-A DOCKER-USER -s 172.30.240.0/28 ! -d 172.30.240.2/32 -j DROP"
THE_MACHINE = "-A INPUT -s 172.30.240.0/28 -j DROP"
OTHER = {"INPUT": "-A INPUT -j ACCEPT", "DOCKER-USER": "-A DOCKER-USER -j RETURN"}
FIREWALL = "sandbox-firewall.sh"


@pytest.fixture
def firewall(machine: Machine) -> Machine:
    machine.program("iptables", IPTABLES)
    for chain, rule in OTHER.items():
        _write(machine, chain, [rule])
    return machine


def _write(machine: Machine, chain: str, rules: list[str]) -> None:
    text = "".join(f"{rule}\n" for rule in rules)
    (machine.folder / chain).write_text(text, encoding="utf-8", newline="\n")


def _rules(machine: Machine, chain: str) -> list[str]:
    return (machine.folder / chain).read_text(encoding="utf-8").splitlines()


def test_the_rules_stand_first_and_in_their_order_however_often(
    firewall: Machine,
) -> None:
    assert firewall.run(FIREWALL, "--check").returncode == 1
    for _ in range(2):
        done = firewall.run(FIREWALL)
        assert done.returncode == 0, done.stderr
        assert _rules(firewall, "INPUT") == [THE_MACHINE, OTHER["INPUT"]]
        assert _rules(firewall, "DOCKER-USER") == [
            METADATA,
            ANSWERS,
            SANDBOX,
            OTHER["DOCKER-USER"],
        ]
        assert firewall.run(FIREWALL, "--check").returncode == 0


def test_rules_that_are_there_are_not_touched(firewall: Machine) -> None:
    """Setting them again would take them away for a moment."""
    assert firewall.run(FIREWALL).returncode == 0
    firewall.program("iptables", f'[ "$2" = -S ] || exit 9\n{IPTABLES}')
    done = firewall.run(FIREWALL)
    assert done.returncode == 0, done.stderr
    assert "already" in done.stdout


@pytest.mark.parametrize(
    ("chain", "rules"),
    [
        ("DOCKER-USER", [ANSWERS, SANDBOX]),
        ("DOCKER-USER", [METADATA, SANDBOX, ANSWERS]),
        # Something in front of ours could let everything through.
        ("DOCKER-USER", [OTHER["DOCKER-USER"], METADATA, ANSWERS, SANDBOX]),
        ("DOCKER-USER", []),
        ("INPUT", [OTHER["INPUT"], THE_MACHINE]),
        ("INPUT", []),
    ],
)
def test_the_check_knows_the_order_and_changes_nothing(
    firewall: Machine, chain: str, rules: list[str]
) -> None:
    assert firewall.run(FIREWALL).returncode == 0
    _write(firewall, chain, rules)
    found = firewall.run(FIREWALL, "--check")
    assert found.returncode == 1
    assert chain in found.stderr
    assert _rules(firewall, chain) == rules
    # And setting them again repairs it.
    assert firewall.run(FIREWALL).returncode == 0
    assert firewall.run(FIREWALL, "--check").returncode == 0


def test_a_rule_that_cannot_be_set_is_an_error(firewall: Machine) -> None:
    firewall.program("iptables", '[ "$2" = -I ] && exit 4; exit 1\n')
    assert firewall.run(FIREWALL).returncode != 0
    assert firewall.run(FIREWALL, "--check").returncode == 1


# --- The backup ----------------------------------------------------------------------

BACKUP = "backup-postgres.sh"
MARKER = "the content of the database"
DOCKER = f"""
case "$*" in
*pg_dump*)
    echo "$*" >"$RULES/asked"
    echo '{MARKER}'
    ls -A "$BACKUP_DIR" >"$RULES/during"
    exit "$DUMP_ENDS" ;;
*pg_restore*) cat >"$RULES/restored"; exit "$RESTORE_ENDS" ;;
esac
"""
PLAIN = {"BACKUP_PLAIN": "yes"}
needs_gpg = pytest.mark.skipif(shutil.which("gpg") is None, reason="needs gpg")


@pytest.fixture
def backup(machine: Machine) -> Any:
    machine.program("docker", DOCKER)
    folder = machine.folder / "backups"
    folder.mkdir()
    key = machine.folder / "phrase"
    key.write_text("a throwaway phrase", encoding="utf-8")

    def run(**changes: str) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
        environment = {
            "BACKUP_DIR": folder.as_posix(),
            "BACKUP_KEY_FILE": key.as_posix(),
            "BACKUP_PLAIN": "",
            "BACKUP_KEEP": "14",
            "DUMP_ENDS": "0",
            "RESTORE_ENDS": "0",
        }
        done = machine.run(BACKUP, **{**environment, **changes})
        return done, sorted(folder.iterdir())

    return run


@pytest.mark.parametrize(
    "encrypted", [pytest.param(True, marks=needs_gpg), pytest.param(False)]
)
def test_a_copy_is_read_again_and_then_gets_its_name(
    backup: Any, machine: Machine, encrypted: bool
) -> None:
    done, files = backup(**({} if encrypted else {**PLAIN, "BACKUP_KEY_FILE": ""}))
    assert done.returncode == 0, done.stderr
    (file,) = files
    end = r"\.dump\.gpg" if encrypted else r"\.dump"
    assert re.fullmatch(rf"codesage-\d{{8}}T\d{{6}}Z{end}", file.name)
    # What was checked is the copy itself: it went through gpg and back.
    restored = (machine.folder / "restored").read_text(encoding="utf-8")
    assert restored == f"{MARKER}\n"
    assert (MARKER.encode() in file.read_bytes()) is not encrypted


def test_another_database_can_be_named(backup: Any, machine: Machine) -> None:
    plain = {**PLAIN, "BACKUP_KEY_FILE": ""}
    for name in ("", "codesage_before_restore"):
        done, _ = backup(**plain, BACKUP_DATABASE=name)
        assert done.returncode == 0, done.stderr
        asked = (machine.folder / "asked").read_text(encoding="utf-8")
        assert f"-e BACKUP_DATABASE={name} " in asked
        assert '-d "${BACKUP_DATABASE:-$POSTGRES_DB}"' in asked


@needs_gpg
def test_with_a_key_nothing_plain_is_ever_written(
    backup: Any, machine: Machine
) -> None:
    done, _ = backup()
    assert done.returncode == 0, done.stderr
    during = (machine.folder / "during").read_text(encoding="utf-8").split()
    assert all(name.endswith(".gpg") for name in during)
    script = (INFRA / BACKUP).read_text(encoding="utf-8")
    assert 'dump | crypt --symmetric --cipher-algo AES256 --output "$PART"' in script


@pytest.mark.parametrize("key", [pytest.param(True, marks=needs_gpg), False])
@pytest.mark.parametrize("fails", ["DUMP_ENDS", "RESTORE_ENDS"])
def test_a_failed_half_of_the_pipe_fails_the_whole(
    backup: Any, key: bool, fails: str
) -> None:
    kind = {} if key else {**PLAIN, "BACKUP_KEY_FILE": ""}
    done, files = backup(**kind, **{fails: "1"})
    assert done.returncode == 1
    assert "backup: " in done.stderr
    assert files == []


@pytest.mark.parametrize(
    "changes",
    [
        {"BACKUP_KEY_FILE": ""},
        {"BACKUP_KEY_FILE": "", "BACKUP_PLAIN": "no"},
        {"BACKUP_KEY_FILE": "/not/there"},
        # Both: nobody knows what was meant.
        PLAIN,
        {"BACKUP_KEEP": "0"},
    ],
)
def test_nothing_is_written_in_plain_unless_it_is_asked_for(
    backup: Any, machine: Machine, changes: dict[str, str]
) -> None:
    done, files = backup(**changes)
    assert done.returncode == 1
    assert files == []
    assert not (machine.folder / "during").exists()


def test_old_copies_and_unfinished_ones_go_and_nothing_else(
    backup: Any, machine: Machine
) -> None:
    folder = machine.folder / "backups"
    old = [f"codesage-2026010{day}T000000Z.dump{end}" for day, end in
           ((1, ""), (2, ".gpg"), (3, ""))]  # fmt: skip
    for name in (*old, ".part-codesage-20260101T000000Z.dump", "notes.txt"):
        (folder / name).write_text("x", encoding="utf-8")
    done, files = backup(**PLAIN, BACKUP_KEY_FILE="", BACKUP_KEEP="2")
    assert done.returncode == 0, done.stderr
    names = [file.name for file in files]
    assert len(names) == 3
    assert names[0] == old[2] and names[2] == "notes.txt"


# --- The check of the network --------------------------------------------------------


@pytest.mark.parametrize(
    ("leak", "ends"),
    [
        (None, 0),
        ("tunnel", 1),
        ("direct", 1),
        ("name", 1),
        ("proxy is off", 1),
    ],
)
def test_the_egress_check_finds_a_way_out(leak: str | None, ends: int) -> None:
    check = runpy.run_path(str(INFRA / "check-egress.py"))
    wanted: dict[str, bool] = check["TUNNELS"]
    assert sorted(name for name, ok in wanted.items() if ok) == [
        "files.pythonhosted.org:443",
        "pypi.org:443",
    ]

    def tunnel(target: str) -> bool:
        if leak == "proxy is off":
            raise ConnectionRefusedError
        return wanted[target] or leak == "tunnel"

    space = check["main"].__globals__
    space["tunnel"] = tunnel
    space["resolves"] = lambda _: leak == "name"
    space["direct"] = lambda _: leak == "direct"
    assert check["main"]() == ends
