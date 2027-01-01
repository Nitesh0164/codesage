"""The parts CI runs side by side must be the whole suite, and nothing twice."""

from collections import Counter

import pytest
import yaml

from support.parts import TESTS_DIR, files_of_part

CI = TESTS_DIR.parents[1] / ".github" / "workflows" / "ci.yml"


def test_every_file_is_in_exactly_one_part_of_ci() -> None:
    job = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]["backend-tests"]
    parts = job["strategy"]["matrix"]["part"]
    files = [path.name for path in TESTS_DIR.glob("test_*.py")]

    counted = Counter(name for part in parts for name in files_of_part(part, files))

    assert counted == Counter(files)
    assert [part.split("/") for part in parts] == [
        [str(n), str(len(parts))] for n in range(1, len(parts) + 1)
    ]


@pytest.mark.parametrize("part", ["", "0/4", "5/4", "1", "a/b", "1/4 ", "10/12"])
def test_a_part_that_makes_no_sense_is_refused(part: str) -> None:
    with pytest.raises(pytest.UsageError, match="CODESAGE_TEST_PART"):
        files_of_part(part, ["test_a.py"])
