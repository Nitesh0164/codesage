r"""Secrets out of a text, before it may leave this machine.

Each one becomes ``[REDACTED:<type>]``. The text keeps its lines, so every line
number stays right, and whoever reads it still sees THAT a password is written
in the code; that is worth a comment.

Three kinds of rules:

- **Shape.** Keys with a known form (GitHub, OpenAI, AWS, Google, Slack, ...),
  private-key blocks, passwords in URLs. Some are our own, some come from
  detect-secrets.
- **Name.** A string that is given to something called ``password``, however it gets
  there: as an argument, a default, the second half of a pair. In comments and
  strings also without quotes, as in YAML or a connection string. What is only a
  reference stays: ``password = get_password()`` is code.
- **Randomness.** A quoted string that looks like nothing a person would write.

In doubt it is replaced: a word too many costs a little of the review, a key too
few cannot be taken back. What is NOT found:

- a password in a sentence ("the password is ..."), or of several words without
  quotes, and one made of letters only after ``password:`` in a comment;
- a secret under a harmless name that looks like a word, or is returned by a
  function (``def password(): return "..."``);
- a known key that is put together from pieces under a harmless name;
- one that is only recognised by what stands around it: in XML, in a cookie, after
  ``sshpass -p``, ``password is "..."``, ``x if password else "..."``;
- one written as a placeholder without a digit: ``<sesame>``, ``{sesame}``.

**detect-secrets** is made for scanning files: it opens them by name, keeps its
settings in a global, and can ask the provider whether a key works. None of that
is used. We take the patterns of its detectors and the entropy function, which
are plain data and arithmetic. Its keyword detector and a few others are left
out: on a hostile line their time grows with the square of its length, and our
own rules cover the same.

**Time.** All rules together are linear in the length of the text. Patterns cannot
start in the middle of what they match, or are limited in length, and ``*+``
(possessive) never gives back what it took.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from keyword import iskeyword
from types import MappingProxyType

from detect_secrets.plugins.artifactory import ArtifactoryDetector
from detect_secrets.plugins.azure_storage_key import AzureStorageKeyDetector
from detect_secrets.plugins.base import RegexBasedDetector
from detect_secrets.plugins.discord import DiscordBotTokenDetector
from detect_secrets.plugins.gitlab_token import GitLabTokenDetector
from detect_secrets.plugins.high_entropy_strings import (
    Base64HighEntropyString,
    HexHighEntropyString,
)
from detect_secrets.plugins.mailchimp import MailchimpDetector
from detect_secrets.plugins.pypi_token import PypiTokenDetector
from detect_secrets.plugins.sendgrid import SendGridDetector
from detect_secrets.plugins.square_oauth import SquareOAuthDetector
from detect_secrets.plugins.stripe import StripeDetector
from detect_secrets.plugins.telegram_token import TelegramBotTokenDetector
from detect_secrets.plugins.twilio import TwilioKeyDetector

from app.review.assigned_strings import (
    PLACEHOLDER,
    Kind,
    Token,
    given_strings,
    has,
    is_secret,
    read_tokens,
)

# Nobody writes such a line by hand. It is data, and is left out completely.
MAX_LINE_CHARS = 4_000

KEY_BLOCK = "private_key"
ENCODED_DATA = "encoded_data"
LONG_LINE = "long_line"
URL_LOGIN = "url_password"
ASSIGNMENT = "assignment"
HIGH_ENTROPY = "high_entropy"

MARK = re.compile(r"\[REDACTED:([a-z0-9_]+)\]")


@dataclass(frozen=True)
class Redacted:
    text: str = field(repr=False)
    # How many marks of each type are in the text.
    counts: Mapping[str, int]


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    type: str


def redact(text: str, *, is_python: bool = True) -> Redacted:
    """``is_python=False`` for every other kind of file. In YAML or a ``.ini`` file
    ``password: sesame`` is no annotation but a password."""
    text, long_lines = _without_long_lines(text)
    seen, offsets = _as_it_looks(text)
    tokens = read_tokens(seen)
    # The order decides the name when two rules find the same thing: the most
    # telling one first.
    spans = [
        *_private_keys(seen),
        *_known_shapes(seen),
        *_passwords_in_urls(seen),
        *_assignments(seen),
        *_in_prose(seen, tokens if is_python else [Token(Kind.STRING, 0, len(seen))]),
        *(() if is_python else _in_settings(seen)),
        *(_Span(*place, ASSIGNMENT) for place in given_strings(seen, tokens)),
        *_random_strings(seen),
    ]
    if offsets is not None:
        spans = [
            _Span(offsets[span.start], offsets[span.end - 1] + 1, span.type)
            for span in spans
        ]
    counts: Counter[str] = Counter()
    if long_lines:
        counts[LONG_LINE] = long_lines
    pieces: list[str] = []
    position = 0
    for span in _merged(spans):
        pieces += (text[position : span.start], f"[REDACTED:{span.type}]")
        counts[span.type] += 1
        position = span.end
    pieces.append(text[position:])
    return Redacted("".join(pieces), MappingProxyType(dict(sorted(counts.items()))))


def _merged(spans: Sequence[_Span]) -> Iterator[_Span]:
    """Without overlaps. Two that overlap become one that covers both: half a key
    must not be left over."""
    ranked = sorted(enumerate(spans), key=lambda item: item[1].start)
    current: _Span | None = None
    best = 0
    for rank, span in ranked:
        if current is None or span.start >= current.end:
            if current is not None:
                yield current
            current, best = span, rank
            continue
        name = span.type if rank < best else current.type
        best = min(rank, best)
        current = _Span(current.start, max(current.end, span.end), name)
    if current is not None:
        yield current


def _without_long_lines(text: str) -> tuple[str, int]:
    lines = text.split("\n")
    found = 0
    for index, line in enumerate(lines):
        if len(line) > MAX_LINE_CHARS:
            lines[index] = f"[REDACTED:{LONG_LINE}]"
            found += 1
    return "\n".join(lines), found


# Letters of other alphabets that look like ours. What is only another form of the
# same letter (wide, bold, ...) is left to NFKC.
_LOOKALIKES = dict(
    zip(
        "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0455\u0456\u0458\u0501"
        "\u051b\u051d\u04bb \u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420"
        "\u0421\u0422\u0423\u0425\u0405\u0406\u0408 \u03bf\u03b1\u03c1\u03bd"
        " \u0391\u0392\u0395\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4"
        "\u03a7\u03a5\u0396 \u0131\u0261\u0251",
        "aeopcyxsijdqwh ABEKMHOPCTYXSIJ oapv ABEHIKMNOPTXYZ iga",
        strict=True,
    )
)
# Invisible, but not in the category of such characters.
_ALSO_INVISIBLE = re.compile("[\u034f\u115f\u1160\u3164\uffa0\ufe00-\ufe0f]")


def _plain(char: str) -> str:
    if unicodedata.category(char) == "Cf" or _ALSO_INVISIBLE.match(char):
        return ""
    other = _LOOKALIKES.get(char) or unicodedata.normalize("NFKC", char)
    # Only letters and digits: a wide quote is none for Python either.
    return other if len(other) == 1 and other.isalnum() else char


def plain_letters(text: str) -> str:
    """Without what the eye does not see, and with one spelling for what looks the
    same. To recognise names; not for showing."""
    if text.isascii():
        return text
    return text.translate({ord(char): _plain(char) for char in set(text)})


def _as_it_looks(text: str) -> tuple[str, list[int] | None]:
    """The same for a whole text, and where each of its characters was. None: all
    of them are where they were."""
    seen = plain_letters(text)
    if len(seen) == len(text):
        return seen, None
    gone = {char for char in set(text) if not char.isascii() and not _plain(char)}
    return seen, [at for at, char in enumerate(text) if char not in gone]


# --- Private keys ---------------------------------------------------------------------

_BEGIN = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"|PuTTY-User-Key-File-[0-9]"
)
_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
# What may follow on the same line: a key in one string, with \n written out (or
# \\n, if that string is inside another one), or other characters between its lines.
_SAME_LINE = re.compile(r"(?:[A-Za-z0-9+/=:, \-]|[^\S\n]|\\++[nrtf])*+")
_BEFORE_END = re.compile(r"[A-Za-z0-9+/=\\]|[^\S\n]")
# A line inside a block, also as a piece of a string in code: quotes, commas and
# a comment sign around it.
_KEY_LINE = re.compile(
    r"""(?:[ \t]*+[A-Za-z_]\w{0,40}+[ \t]*+\+=)?+"""
    r"""[\s"'`,;()\[\]\#*>|]*+(?:[bBrRuUfF]{1,2}["'])?"""
    r"""(?P<body>[A-Za-z0-9+/]*+={0,2}+)"""
    r"""(?:\\++[nrtf]|[\s"'`,;()\[\]\\+|])*+"""
)
_KEY_HEADER = re.compile(
    r"""[\s"'`\#*>|]*+(?:[bBrRuUfF]{1,2}["'])?"""
    r"""(?P<body>(?:Proc-Type|DEK-Info|Comment|Version|Hash|Encryption"""
    r"""|Public-Lines|Private-Lines|Private-MAC|Key-Derivation)\s?:[^"'`\\\n]*+)"""
)
# The middle of a block whose ends are not in the text.
_MIN_LONE_BODY = 40
# A very long class name alone on a line has the same characters, but is made of
# words. In a key the kind of character changes after one or two.
_WORD = re.compile(r"[A-Z]?[a-z]++|[A-Z]++|[0-9]++|[+/=]++")
_MAX_KEY_WORD = 3.5


def _private_keys(text: str) -> Iterator[_Span]:
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)

    def inside(index: int) -> tuple[bool, _Span | None]:
        """(is it a line of a key, what to remove from it)."""
        line = lines[index]
        found = _KEY_LINE.fullmatch(line) or _KEY_HEADER.match(line)
        if found is None:
            return False, None
        start, end = found.span("body")
        if start == end:
            return True, None
        offset = starts[index]
        return True, _Span(offset + start, offset + end, KEY_BLOCK)

    def walk(indexes: range) -> Iterator[_Span]:
        """Away from a BEGIN or an END, as long as it looks like a key. Not simply
        up to the other end: in code that READS keys both words are there, with
        ordinary lines in between."""
        for index in indexes:
            is_key, span = inside(index)
            if not is_key:
                return
            if span is not None:
                yield span

    for index, line in enumerate(lines):
        offset = starts[index]
        begins = ends = False
        for marker in _BEGIN.finditer(line):
            begins = True
            rest = _SAME_LINE.match(line, marker.end())
            end = rest.end() if rest is not None else marker.end()
            yield _Span(offset + marker.start(), offset + end, KEY_BLOCK)
        previous = 0
        for marker in _END.finditer(line):
            ends = True
            # The last line of the key may be in front of it.
            start = marker.start()
            while start > previous and _BEFORE_END.match(line, start - 1):
                start -= 1
            previous = marker.end()
            yield _Span(offset + start, offset + previous, KEY_BLOCK)
        if begins:
            yield from walk(range(index + 1, len(lines)))
        if ends:
            yield from walk(range(index - 1, -1, -1))
        if not begins and not ends:
            found = _KEY_LINE.fullmatch(line)
            body = found.group("body") if found is not None else ""
            if (
                found is not None
                and len(body) >= _MIN_LONE_BODY
                and has(body, str.islower, str.isupper, str.isdigit)
                and len(body) <= _MAX_KEY_WORD * len(_WORD.findall(body))
            ):
                start, end = found.span("body")
                yield _Span(offset + start, offset + end, ENCODED_DATA)


# --- Known shapes ---------------------------------------------------------------------


def _with_digit(value: str) -> bool:
    return has(value, str.isdigit)


def _anything(value: str) -> bool:
    return True


def _no_word(value: str) -> bool:
    return not value.isalpha() or not (value.islower() or value.istitle())


# (type, pattern, and a last look at what it found). If the pattern has a group,
# the group is the secret.
_OWN_SHAPES: tuple[tuple[str, re.Pattern[str], Callable[[str], bool]], ...] = (
    (
        "github_token",
        re.compile(r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_.\-]{20,}"),
        _with_digit,
    ),
    (
        # Also the keys of other providers that begin like this.
        "openai_key",
        re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}"),
        _with_digit,
    ),
    (
        "aws_key",
        re.compile(
            r"(?<![A-Za-z0-9])(?:A3T[A-Z0-9]|ABIA|ACCA|AKIA|ASIA)[A-Z0-9]{16}"
            r"(?![A-Za-z0-9])"
        ),
        _anything,
    ),
    (
        "google_key",
        re.compile(
            r"AIza[A-Za-z0-9_\-]{35}|GOCSPX-[A-Za-z0-9_\-]{20,}"
            r"|(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_\-]{20,}"
        ),
        _anything,
    ),
    (
        "slack_token",
        re.compile(
            r"xox[abceoprs]-[A-Za-z0-9\-]{10,}|xapp-[A-Za-z0-9\-]{20,}"
            r"|hooks\.slack\.com/services/[A-Za-z0-9_/]{20,}"
        ),
        _with_digit,
    ),
    (
        "jwt",
        re.compile(
            r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{5,}+\.[A-Za-z0-9_\-]{5,}+"
            r"(?:\.[A-Za-z0-9_\-]*+)?"
        ),
        _anything,
    ),
    ("npm_token", re.compile(r"npm_[A-Za-z0-9]{36}"), _with_digit),
    (
        "bearer_token",
        re.compile(r"(?i:\bbearer)[ \t]{1,5}+([A-Za-z0-9._~+/=\-]{16,}+)"),
        _anything,
    ),
    (
        "authorization",
        re.compile(
            r"(?i:\bauthorization)[\"'\\\]]{0,4}+[ \t]{0,9}+[:=,][ \t]{0,9}+"
            r"[\"'\\]{0,2}+"
            r"(?:[A-Za-z\-]{1,20}[ \t]{1,5}+)?([A-Za-z0-9._~+/=\-]{6,}+)"
        ),
        _no_word,
    ),
    (
        "authorization",
        re.compile(
            r"\b(?i:basic|token|api-?key)[ \t]{1,5}+([A-Za-z0-9._~+/=\-]{12,}+)"
        ),
        lambda value: _no_word(value) and has(value, str.isupper, str.islower),
    ),
    # A private key in base64 once more, as it is put in environment variables.
    (KEY_BLOCK, re.compile(r"LS0tLS1CRUdJTi[A-Za-z0-9+/=]*+"), _anything),
)
_DETECTORS: tuple[RegexBasedDetector, ...] = (
    ArtifactoryDetector(),
    AzureStorageKeyDetector(),
    DiscordBotTokenDetector(),
    GitLabTokenDetector(),
    MailchimpDetector(),
    PypiTokenDetector(),
    SendGridDetector(),
    SquareOAuthDetector(),
    StripeDetector(),
    TelegramBotTokenDetector(),
    TwilioKeyDetector(),
)
# Some of their patterns take the quote or the space next to the key as well.
_AROUND = ' \t\r\n"=:'


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


_BORROWED = tuple(
    (_slug(detector.secret_type), pattern)
    for detector in _DETECTORS
    for pattern in detector.denylist
)


def _known_shapes(text: str) -> Iterator[_Span]:
    for type_, pattern, is_real in _OWN_SHAPES:
        for found in pattern.finditer(text):
            group = 1 if pattern.groups else 0
            if is_real(found.group(group)):
                yield _Span(*found.span(group), type_)
    for type_, pattern in _BORROWED:
        for found in pattern.finditer(text):
            # The whole match and not its groups: theirs are only parts of the key.
            value = found.group()
            start = found.start() + len(value) - len(value.lstrip(_AROUND))
            end = found.end() - (len(value) - len(value.rstrip(_AROUND)))
            if _with_digit(value):
                yield _Span(start, end, type_)


# --- Passwords ------------------------------------------------------------------------

# The password goes up to the last @, whatever is in it. `host:8000/a@b` has none.
_URL = re.compile(
    r"""://(?P<user>[^\s:/?#@"'<>\\]{0,256})"""
    r"""(?::(?!\d{1,5}[/?#])(?P<value>[^\s"'\\]{1,256}))?@"""
)


def _passwords_in_urls(text: str) -> Iterator[_Span]:
    for found in _URL.finditer(text):
        for part in ("user", "value"):
            value = found.group(part)
            if not value or PLACEHOLDER.fullmatch(value) is not None:
                continue
            # GitHub takes a token as the name of the user.
            if part == "value" or (len(value) >= 12 and _with_digit(value)):
                yield _Span(*found.span(part), URL_LOGIN)


# A string in quotes, on one line. Of a longer one, its first line.
_STRING = (
    r"""(?:(?:\"{3}|'{3})(?P<long>[^\n"']*+)"""
    r"""|"(?P<double>(?:[^"\\\n]|\\.)*+)"|'(?P<single>(?:[^'\\\n]|\\.)*+)')"""
)
_GAP = r"\s{0,50}+"
# The value is only looked at (?=...), not taken: it may be a piece of text with
# another assignment inside, such as JSON or a command line.
_QUOTED = re.compile(
    r"(?<!\w)(?P<name>[A-Za-z_]\w*+)(?="
    # settings["name"] = ..., {"name": ...}
    r"""(?P<close>["']\]?+)?+"""
    # name: str = ...
    r"(?:[ \t]{0,20}+:[ \t]{0,20}+[A-Za-z_][\w.\[\], |]{0,80}?(?=[ \t]{0,20}=))?"
    rf"{_GAP}(?P<sign>:=|[=!]=|=|:){_GAP}\(?+{_GAP}"
    r"(?:(?:\w{1,40}\.)?(?:SecretStr|SecretBytes|Field)"
    rf"\({_GAP}(?:default{_GAP}={_GAP})?)?"
    rf"[bBrRuUfF]{{0,2}}{_STRING})"
)
# {\"name\": \"value\"}: JSON inside a string.
_ESCAPED = re.compile(
    r"""(?<!\w)(?P<name>[A-Za-z_]\w*+)\\["']\s{0,10}+:\s{0,10}+"""
    r"""\\["'](?P<value>[^"'\\\n]*+)"""
)
# os.getenv("name", "value"): the value for when it is not set.
_DEFAULT = re.compile(
    rf"""\b(?:getenv|putenv|setenv|setdefault|get)\({_GAP}["'](?P<name>\w++)["']"""
    rf"{_GAP},{_GAP}[bBrRuUfF]{{0,2}}{_STRING}"
)
# Without quotes: up to a space or a quote.
_NO_SPACE = (
    # & and ; end it only if another name=value follows, or nothing.
    r"""(?P<value>(?:[^\s"'`\\&;]|[&;](?![ \t]{0,9}[A-Za-z_][\w \-]{0,30}=|["'\s]|$))"""
    r"""{3,}+)"""
)
_BARE_VALUE = r"""[^\s"'`#;,&()\[\]{}<>\\]{3,}+"""
# NAME=value, as in a .env file, also in a comment or in a text. Upper case and no
# space: in Python that would be a variable, but nobody writes it like that.
_ENV = re.compile(r"(?<![\w.$\-])(?P<name>[A-Z][A-Z0-9_]*+)=" + _NO_SPACE)
# name=value inside a string: a connection string, a query, a command line. What
# follows tells it from an argument of a call, name=variable.
_INLINE = re.compile(
    rf"""(?<![\w.$\-])-{{0,2}}+(?P<name>[A-Za-z][A-Za-z0-9_\-]*+)=(?P<value>{_BARE_VALUE})"""
    r"""(?=["'&;\\]|[ ]+-{0,2}[A-Za-z][A-Za-z_\-]{0,40}=)"""
)
# settings.password, get_password(), passwords[0]
_CODE = re.compile(
    r"(?:self|cls|os|settings|config|conf|env|args|options)\.|[A-Za-z_][\w.]*+[(\[]"
)


def _assignments(text: str) -> Iterator[_Span]:
    for pattern in (_QUOTED, _DEFAULT):
        for found in pattern.finditer(text):
            group = str(found.lastgroup)
            # `if password: "..."` is no assignment. {"password": "..."} is one.
            is_block = pattern is _QUOTED and (
                found.group("sign") == ":" and not found.group("close")
            )
            if not is_block and is_secret(found.group("name"), found.group(group)):
                yield _Span(*found.span(group), ASSIGNMENT)
    for pattern in (_ESCAPED, _ENV, _INLINE):
        for found in pattern.finditer(text):
            value = found.group("value")
            if _CODE.match(value) is None and is_secret(found.group("name"), value):
                yield _Span(*found.span("value"), ASSIGNMENT)


# --- In comments and strings ----------------------------------------------------------

# password: value, Password=value; X-API-Key: value. Without quotes, so only where no
# code can be: there, `password: str` and `password = other` mean something else.
_BARE = re.compile(
    r"""(?<![\w.$])(?<!\w-)(?P<name>[A-Za-z_][\w\-]*+)[\\"'\]]{0,4}+"""
    r"""[ \t]{0,20}+[:=](?!=)[ \t]{0,20}+[\\"'`]{0,3}+""" + _NO_SPACE
)
_FLAG = re.compile(
    r"""(?<![\w\-])--(?P<name>[A-Za-z][\w\-]*+)[ \t]{1,20}+["']?+""" + _NO_SPACE
)
# curl -u name:password
_USER_FLAG = re.compile(
    r"""(?<![\w\-])(?:-u|--user)[ \t=]{1,9}+["']?+[^\s"':]{1,128}:""" + _NO_SPACE
)
# PASSWORD 'value', IDENTIFIED BY 'value'
_SQL = re.compile(
    r"""\b(?i:password|identified[^"'\n]{1,60}?\bby)[ \t]{1,20}+\\{0,2}["']"""
    r"""(?P<value>[^\s"'\\][^"'\\\n]{2,127}+)\\{0,2}["']"""
)
# - name: DB_PASSWORD
#   value: something
_NAMED = re.compile(
    r"""\bname["']?[ \t]{0,20}+:[ \t]{0,20}+["']?(?P<name>[A-Za-z_][\w.\-]*+)["']?"""
    r"""\s{0,80}+,?+\s{0,80}+["']?value["']?[ \t]{0,20}+:[ \t]{0,20}+["']?+"""
    + _NO_SPACE
)
# password=value and nothing else on the line. Also made of letters only: that is no
# argument of a call, or there would be a comma.
_ALONE = re.compile(
    rf"""^[# \t]{{0,80}}+(?P<name>[A-Za-z][\w\-]*+)=(?P<value>{_BARE_VALUE})"""
    r"""[ \t\r]*+$""",
    re.MULTILINE,
)
# A word, or a reference such as settings.password.
_PLAIN_WORD = re.compile(r"[^\W\d][^\W\d.]*+(?:\.[^\W\d][^\W\d.]*+)*+")
_PUNCTUATION = ".,;:!?()[]"


def _in_prose(text: str, tokens: Sequence[Token]) -> Iterator[_Span]:
    for token in tokens:
        if token.kind not in (Kind.COMMENT, Kind.STRING):
            continue
        for pattern in (_BARE, _FLAG):
            for found in pattern.finditer(text, token.start, token.end):
                value = found.group("value")
                # "password: the one you got", "password=None)"
                if (
                    _PLAIN_WORD.fullmatch(value.strip(_PUNCTUATION)) is None
                    and _CODE.match(value) is None
                    and is_secret(found.group("name"), value)
                ):
                    yield _Span(*found.span("value"), ASSIGNMENT)
        for pattern in (_USER_FLAG, _SQL):
            for found in pattern.finditer(text, token.start, token.end):
                if PLACEHOLDER.fullmatch(found.group("value")) is None:
                    yield _Span(*found.span("value"), ASSIGNMENT)
        for found in _NAMED.finditer(text, token.start, token.end):
            if is_secret(found.group("name"), found.group("value")):
                yield _Span(*found.span("value"), ASSIGNMENT)
        for found in _ALONE.finditer(text, token.start, token.end):
            name, value = found.group("name", "value")
            is_reference = (
                value.lower() == name.lower()
                or iskeyword(value)
                or (_PLAIN_WORD.fullmatch(value) is not None and "." in value)
            )
            if not is_reference and is_secret(name, value):
                yield _Span(*found.span("value"), ASSIGNMENT)


# --- In files that are no Python ------------------------------------------------------

# password: value, db.password = value, export PASSWORD=value: one on each line, so
# the value is the rest of the line, whatever it looks like.
_SETTING = re.compile(
    r"""^[ \t]*+(?:[\-*#;][ \t]*+)?(?:(?:export|ENV|ARG|set)[ \t]++)?["']?"""
    r"""(?P<name>[A-Za-z_][\w.\-]*+)["']?[ \t]*+[:=][ \t]*+["']?+"""
    r"""(?P<value>[^\s"'{\[][^"'\r\n]*+)""",
    re.MULTILINE,
)
# <password>value</password>
_ELEMENT = re.compile(
    r"<(?P<name>[A-Za-z_][\w.\-]*+)(?:[ \t][^<>\n]{0,200})?>(?P<value>[^<>\n]++)</"
)


def _in_settings(text: str) -> Iterator[_Span]:
    for pattern in (_SETTING, _ELEMENT):
        for found in pattern.finditer(text):
            if is_secret(found.group("name"), found.group("value")):
                yield _Span(*found.span("value"), ASSIGNMENT)


# --- Random strings -------------------------------------------------------------------

_MIN_HEX = 16
_BASE64 = Base64HighEntropyString()
_HEX = HexHighEntropyString()


def _is_alphabet(value: str) -> bool:
    """ "abcdef..." is as colourful as a key, but every character is followed by
    the next one."""
    steps = sum(
        ord(after) - ord(before) == 1
        for before, after in zip(value, value[1:], strict=False)
    )
    return steps * 2 >= len(value)


def _random_strings(text: str) -> Iterator[_Span]:
    for detector, needed in (
        (_BASE64, (str.islower, str.isupper, str.isdigit)),
        (_HEX, (str.isalpha, str.isdigit)),
    ):
        for found in detector.regex.finditer(text):
            value = found.group(2)
            if (
                len(value) >= _MIN_HEX
                and has(value, *needed)
                and not _is_alphabet(value)
                and detector.calculate_shannon_entropy(value) > detector.entropy_limit
            ):
                yield _Span(*found.span(2), HIGH_ENTROPY)
