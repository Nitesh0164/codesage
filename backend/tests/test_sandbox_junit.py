"""The report comes out of the sandbox, so its author is an enemy."""

from unittest.mock import patch

import pytest

from app.sandbox import junit
from app.sandbox.junit import MAX_BYTES, MAX_MESSAGE, MAX_TEXT, Outcome, read_report


def report(*cases: str) -> bytes:
    body = "".join(cases)
    return (
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
        f"{body}</testsuite></testsuites>"
    ).encode()


def case(name: str, inside: str = "") -> str:
    return f'<testcase classname="t" name="{name}" time="0.1">{inside}</testcase>'


def test_a_normal_report() -> None:
    found = read_report(
        report(
            case("test_a"),
            case("test_b[1-&lt;2]", '<failure message="assert 1 == 2">a\nb</failure>'),
            case("test_c", '<error message="failed on setup">x</error>'),
            case("test_d", '<skipped type="pytest.skip" message="no" />'),
            case("test_e", "<system-out>printed</system-out>"),
        )
    )
    assert found is not None
    assert [(one.name, one.outcome) for one in found] == [
        ("test_a", Outcome.PASSED),
        ("test_b", Outcome.FAILED),
        ("test_c", Outcome.ERROR),
        ("test_d", Outcome.SKIPPED),
        ("test_e", Outcome.PASSED),
    ]
    assert (found[1].message, found[1].text) == ("assert 1 == 2", "a\nb")
    assert found[4].text == ""
    assert "a\nb" not in repr(found)


def test_without_the_outer_element() -> None:
    found = read_report(b'<testsuite><testcase name="test_a"/></testsuite>')
    assert found is not None
    assert len(found) == 1


def test_the_first_of_two_problems_counts() -> None:
    inside = '<failure message="one">1</failure><error message="two">2</error>'
    (found,) = read_report(report(case("test_a", inside))) or ()
    assert (found.outcome, found.message, found.text) == (Outcome.FAILED, "one", "1")


def test_long_texts_are_cut() -> None:
    long = f'<failure message="{"m" * 5_000}">{"t" * 20_000}<b>x</b></failure>'
    (found,) = read_report(report(case("test_a", long))) or ()
    assert (len(found.message), len(found.text)) == (MAX_MESSAGE, MAX_TEXT)


BOMB = b"""<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>
<testsuite><testcase name="&b;"/></testsuite>"""
OUTSIDE = b"""<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>
<testsuite><testcase name="test_a"><failure>&a;</failure></testcase></testsuite>"""


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not xml",
        b"<testsuite>",
        BOMB,
        OUTSIDE,
        b'<!DOCTYPE x SYSTEM "http://evil.test/x.dtd"><testsuite/>',
        b"<?evil x?><testsuite/>",
        BOMB.decode().encode("utf-16"),
        b'<?xml version="1.0" encoding="utf-16"?><testsuite>\xff</testsuite>',
        b"<testsuite>\xff</testsuite>",
        b"<testsuite>&unknown;</testsuite>",
        b"<testsuite/><testsuite/>",
        report(case("")),
        report(case("[only-values]")),
        report(case("x" * 201)),
        report("<testcase/>"),
        report(case("a", "<a><b><c><d><e><f/></e></d></c></b></a>")),
        b"<a>" * 50_000,
        report(" " * MAX_BYTES),
    ],
    ids=range(19),
)
def test_what_is_odd_is_no_report(content: bytes) -> None:
    assert read_report(content) is None


def test_there_are_not_endless_many() -> None:
    assert read_report(report(*[case("test_a")] * 200)) is not None
    assert read_report(report(*[case("test_a")] * 201)) is None
    with patch.object(junit, "MAX_ELEMENTS", 3):
        assert read_report(report(case("a"))) is not None
        assert read_report(report(case("a", "<b/>"))) is None


def test_a_case_in_the_wrong_place_does_not_count() -> None:
    hidden = '<properties><testcase name="test_x"/></properties>'
    assert read_report(report(case("test_a", hidden))) is not None
    (found,) = read_report(report(case("test_a", hidden))) or ()
    assert found.name == "test_a"
