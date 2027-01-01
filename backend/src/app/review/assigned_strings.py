"""Which strings in a piece of Python are given to a name that sounds secret.

Python's own tokenizer and parser give up on a file that is not right, and need
unlimited depth for a hostile one. What is needed here is less: where the strings
are, and which name each one is given to. That can be read from any text, in one
pass from left to right.

Part of ``redaction``, which explains the rules. Nothing else should use it.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from keyword import iskeyword

# Nothing but references to something that is somewhere else, and what stands
# between them: {password}, ${PASSWORD}, %(password)s, <password>, ***
# A digit makes it a value: nobody calls a placeholder <hunter2>.
PLACEHOLDER = re.compile(
    r"(?:\{[^{}\d]*+\}|\{\d{1,2}\}|\$\{\w++\}|\$[A-Z_]++(?!\w)|%\(\w*+\)[sdr]|%[sdr]"
    r"|<[^<>\d]*+>|\*|\.|[\s:/@,_\-]|\[REDACTED:[a-z0-9_]++\])*+"
)


def has(text: str, *kinds: Callable[[str], bool]) -> bool:
    return all(any(kind(char) for char in text) for kind in kinds)


# --- Names and values -----------------------------------------------------------------

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SECRET_WORD = re.compile(
    r"passw(?:or)?d|passwort|passphrase|contrase|pwd|secret|credential"
    r"|(?:api|access|auth|private|encryption|signing|client|service|account|master"
    r"|db|database)_?key"
    r"|(?:access|auth|api|bot|refresh|bearer|session|oauth|webhook|personal)_?token"
    r"|(?:^|_)(?:pass|pw|creds)$"
)
# Often harmless: the key of a dictionary, a token of a parser.
_MAYBE_WORD = re.compile(r"token|key|auth|salt|cert|signature")
# password_field, token_url: about a secret, not one.
_ABOUT = re.compile(
    r"_(?:url|uri|endpoint|type|names?|fields?|header|path|file|dir|label|hint"
    r"|prefix|suffix|regex|pattern|length|len|size|policy|env|var|ids?|ttl|days"
    r"|count|limit|message|msg|error|title|text|help|version|algorithm|scheme"
    r"|format|column|table|class|template|view|form|widget|hasher|provider|backend"
    r"|validator|status|state|mode|required|enabled|expiry|expires)$"
)
# Not a word, a path or an address.
_CHOSEN = re.compile(
    r"(?![a-z]{1,10}://)(?=[^\d!$%&*+=?@#^~]*+[\d!$%&*+=?@#^~])\S{4,128}"
)
_RANDOM_LOOKING = re.compile(r"[A-Za-z0-9+/=_\-.~]{16,}")


class _Level(IntEnum):
    """How much a string has to look like a secret to be taken for one."""

    # Not at all a place for one.
    NEVER = 0
    # Nothing else looks like it.
    RANDOM = 1
    # Could be a password: has a digit or a sign, and no space.
    CHOSEN = 2
    # Whatever it is.
    ALWAYS = 3


def _grade(name: str) -> _Level:
    """What is expected under this name."""
    plain = _CAMEL.sub("_", name).replace("-", "_").lower()
    if _SECRET_WORD.search(plain) is not None:
        return _Level.ALWAYS if _ABOUT.search(plain) is None else _Level.RANDOM
    if plain.endswith("token"):
        return _Level.CHOSEN
    return _Level.NEVER if _MAYBE_WORD.search(plain) is None else _Level.RANDOM


def _takes(level: _Level, value: str) -> bool:
    if (
        level is _Level.NEVER
        or len(value) < 3
        or PLACEHOLDER.fullmatch(value) is not None
    ):
        return False
    if level is _Level.ALWAYS:
        return True
    if level is _Level.CHOSEN and _CHOSEN.fullmatch(value) is not None:
        return True
    return _RANDOM_LOOKING.fullmatch(value) is not None and has(
        value, str.isalpha, str.isdigit
    )


def is_secret(name: str, value: str) -> bool:
    return _takes(_grade(name), value)


# --- Tokens ---------------------------------------------------------------------------


class Kind(IntEnum):
    NAME = 0
    STRING = 1
    COMMENT = 2
    SIGN = 3


@dataclass(frozen=True, slots=True)
class Token:
    kind: Kind
    # Of a string: what is between the quotes.
    start: int
    end: int
    text: str = field(default="", repr=False)


_TOKEN = re.compile(
    r"""(?P<space>(?:[^\S\n]|\\\r?\n)++)|(?P<comment>\#[^\n]*+)"""
    r"""|(?:[bB][rR]?|[rR][bBfF]?|[fF][rR]?|[uU])?(?P<quote>\"{3}|'{3}|["'])"""
    r"""|(?P<name>[^\W\d]\w*+)|(?P<number>\d[\w.]*+)"""
    r"""|(?P<sign>==|!=|:=|->|(?://|\*\*|<<|>>|[+\-*/|&%@^<>])=|[\s\S])"""
)
# Up to the quote that ends it. Without one: to the end of the line, or of the text.
_BODY = {
    '"': re.compile(r'(?:[^"\\\n]|\\[\s\S])*+'),
    "'": re.compile(r"(?:[^'\\\n]|\\[\s\S])*+"),
    '"""': re.compile(r'(?:[^"\\]|\\[\s\S]|"(?!""))*+'),
    "'''": re.compile(r"(?:[^'\\]|\\[\s\S]|'(?!''))*+"),
}


def read_tokens(text: str) -> list[Token]:
    tokens: list[Token] = []
    position = 0
    while (found := _TOKEN.match(text, position)) is not None:
        position = found.end()
        quote = found.group("quote")
        if quote is not None:
            body = _BODY[quote].match(text, position)
            end = position if body is None else body.end()
            tokens.append(Token(Kind.STRING, position, end, text[position:end]))
            position = end + len(quote) if text.startswith(quote, end) else end
        elif found.group("comment") is not None:
            tokens.append(Token(Kind.COMMENT, *found.span()))
        elif found.group("name") is not None:
            tokens.append(Token(Kind.NAME, *found.span(), found.group()))
        elif found.group("space") is None:
            # A number is as uninteresting as most signs.
            tokens.append(Token(Kind.SIGN, *found.span(), found.group("sign") or "0"))
    return tokens


# --- What each string is given to -----------------------------------------------------

# The first argument says where it is, the others may be the value itself.
_LOOKUPS = frozenset(
    {
        "get",
        "getenv",
        "env",
        "config",
        "environ",
        "pop",
        "setdefault",
        "setenv",
        "putenv",
        "getattr",
        "setattr",
        "set",
        "add_header",
        "set_header",
        "putheader",
        "header",
        "str_env",
    }
)
# What they are given is a question, a place or a pattern.
_NO_VALUES = frozenset(
    {
        "getpass",
        "input",
        "prompt",
        "ask",
        "open",
        "read_text",
        "path",
        "compile",
        "match",
        "search",
        "sub",
        "split",
        "strip",
        "replace",
        "startswith",
        "endswith",
        "join",
        "import_module",
        "read",
        "encode",
        "decode",
    }
)
# They only give back what they get.
_WRAPPERS = frozenset(
    {
        "str",
        "bytes",
        "bytearray",
        "secretstr",
        "secretbytes",
        "field",
        "b64decode",
        "b64encode",
        "cast",
        "literal",
        "quote",
        "quote_plus",
    }
)
_VALUE_ARGUMENTS = frozenset({"default", "value", "fallback", "initial", "const"})
_LOGIN_NAMES = frozenset({"auth", "basic_auth", "http_auth", "login", "userpwd"})
_LOGIN_CALL = re.compile(r"(?:basic|digest|proxy|http)_?auth|(?:^|_)(?:login|log_in)$")
_FETCHES = re.compile(r"_*(?:get|read|load|fetch|find|is|has|no|test|check_for)_")
_NAME_IN_QUOTES = re.compile(r"-{0,2}[A-Za-z_][\w.\-]{0,80}")


class _Role(IntEnum):
    # A statement, or brackets around values.
    PLAIN = 0
    CALL = 1
    INDEX = 2


@dataclass(slots=True)
class _Frame:
    """A statement, or a pair of brackets, while it is read."""

    bracket: str = ""
    role: _Role = _Role.PLAIN
    callee: str = ""
    # For the first value in it, and for all others.
    first: _Level = _Level.NEVER
    rest: _Level = _Level.NEVER
    # For the next string.
    level: _Level = _Level.NEVER
    # By the names since the last comma or sign.
    names: _Level = _Level.NEVER
    # By all names in it.
    all_names: _Level = _Level.NEVER
    # By a string that is a name itself: {"password": ...}, ("password", ...)
    label: _Level = _Level.NEVER
    all_labels: _Level = _Level.NEVER
    is_flag: bool = False
    # The first name since the last comma: the one of name=value.
    head: str = ""
    last_name: str = ""
    # The next brackets hold (user, password).
    is_login: bool = False
    # Between the colon and the = of `name: type = value`.
    in_type: bool = False
    # Brackets inside the type of a name, `Annotated[str, Field(default="...")]`:
    # what is expected under that name.
    typed: _Level = _Level.NEVER
    # Option("value", "--name")
    value: Token | None = None
    # `if ...:`, not `name: type`.
    is_block: bool = False
    is_empty: bool = True
    # The level before a comparison, which ends before the statement does.
    before: _Level | None = None
    # The string before ==, until the name after it is known.
    left: Token | None = None

    def next_part(self, level: _Level) -> None:
        self.level = level
        self.names = self.label = _Level.NEVER
        self.head = ""
        self.in_type = self.is_login = self.is_flag = False
        self.is_empty = True
        self.before = self.left = None

    def end_comparison(self) -> None:
        if self.before is not None:
            self.level = self.before
        self.before = self.left = None
        self.names = _Level.NEVER

    def add(self, level: _Level) -> None:
        self.names = max(self.names, level)
        self.all_names = max(self.all_names, level)


def _open(parent: _Frame, bracket: str, before: Token | None) -> _Frame:
    """The brackets that begin here. What is in them depends on what is called."""
    called = before is not None and (
        before.kind is Kind.STRING
        or before.text in (")", "]")
        or (before.kind is Kind.NAME and not iskeyword(before.text))
    )
    level = parent.level
    if not called or bracket == "{":
        if parent.is_login:
            return _Frame(bracket, first=level, rest=_Level.ALWAYS, level=level)
        return _Frame(bracket, first=level, rest=level, level=level)
    if bracket == "[":
        # data["password"]: where it is, not what it is.
        return _Frame(bracket, _Role.INDEX)
    callee = before.text if before is not None and before.kind is Kind.NAME else ""
    plain = _CAMEL.sub("_", callee).lower()
    compact = callee.lower()
    first = rest = min(level, _Level.CHOSEN)
    if compact in _LOOKUPS:
        first, rest = _Level.NEVER, level
    elif compact in _NO_VALUES:
        first = rest = _Level.NEVER
    elif compact in _WRAPPERS:
        first = rest = level
    elif _FETCHES.match(plain) is not None:
        # get_secret("prod/db1")
        first = rest = _Level.NEVER
    elif level is _Level.NEVER:
        if _LOGIN_CALL.search(plain) is not None:
            rest = _Level.ALWAYS
        else:
            # set_password("...")
            first = rest = min(_grade(callee), _Level.CHOSEN)
    return _Frame(bracket, _Role.CALL, compact, first=first, rest=rest, level=first)


def given_strings(text: str, tokens: Sequence[Token]) -> Iterator[tuple[int, int]]:
    """The start and the end of each one that has to go."""
    code = [token for token in tokens if token.kind is not Kind.COMMENT]
    frames = [_Frame()]
    previous: Token | None = None
    for index, token in enumerate(code):
        frame = frames[-1]
        if token.kind is Kind.STRING:
            is_key = (
                frame.bracket == "{"
                and index + 1 < len(code)
                and code[index + 1].text == ":"
                and code[index + 1].kind is Kind.SIGN
            )
            if frame.is_empty and _NAME_IN_QUOTES.fullmatch(token.text) is not None:
                frame.label = _grade(token.text.lstrip("-"))
                frame.all_labels = max(frame.all_labels, frame.label)
            if frame.callee == "option":
                if token.text.startswith("-"):
                    if frame.value is not None and _takes(
                        frame.label, frame.value.text
                    ):
                        yield from _lines_of(text, frame.value)
                elif frame.is_empty and frame.value is None:
                    frame.value = token
            another_flag = frame.is_flag and token.text.startswith("-")
            if not is_key and not another_flag and _takes(frame.level, token.text):
                yield from _lines_of(text, token)
            frame.is_empty = False
        elif token.kind is Kind.NAME:
            if iskeyword(token.text):
                if frame.in_type:
                    # `str | None` says nothing about the name.
                    pass
                elif token.text == "or" and _is_last_choice(code, index):
                    # password or "..."
                    if _takes(frame.names, code[index + 1].text):
                        yield from _lines_of(text, code[index + 1])
                    frame.end_comparison()
                elif token.text == "in" and frame.names is not _Level.NEVER:
                    frame.before, frame.level = frame.level, frame.names
                else:
                    frame.end_comparison()
                if frame.is_empty and not frame.bracket:
                    frame.is_block = True
            elif not frame.in_type:
                level = _grade(token.text)
                frame.add(level)
                frame.head = frame.head or token.text
                frame.last_name = token.text
                if frame.left is not None and _takes(level, frame.left.text):
                    yield from _lines_of(text, frame.left)
            frame.is_empty = False
        elif token.text in ("(", "[", "{"):
            frame.is_empty = False
            opened = _open(frame, token.text, previous)
            opened.typed = frame.names if frame.in_type else frame.typed
            frames.append(opened)
        elif token.text in (")", "]", "}"):
            if len(frames) > 1:
                frames.pop()
                outer = frames[-1]
                level = _Level.NEVER
                if frame.role is _Role.INDEX or frame.callee in _LOOKUPS:
                    level = frame.all_labels
                if frame.role is not _Role.CALL:
                    level = max(level, frame.all_names)
                if not outer.in_type:
                    outer.add(level)
                if outer.left is not None and _takes(level, outer.left.text):
                    yield from _lines_of(text, outer.left)
        else:
            _sign(frame, token.text, previous)
        previous = token


def _is_last_choice(code: Sequence[Token], index: int) -> bool:
    """Is a string after this `or`, and not one that is compared with something?"""
    after = code[index + 1 : index + 3]
    return (
        bool(after)
        and after[0].kind is Kind.STRING
        and (len(after) == 1 or after[1].text not in ("==", "!=", "in", "not", "is"))
    )


def _sign(frame: _Frame, sign: str, before: Token | None) -> None:
    if sign in ("==", "!="):
        is_string = before is not None and before.kind is Kind.STRING
        frame.left = before if is_string else None
        if frame.names is not _Level.NEVER:
            frame.before = frame.level
            frame.level = max(frame.level, frame.names)
        frame.names = _Level.NEVER
    elif sign in ("=", ":=") or (sign.endswith("=") and sign not in ("<=", ">=")):
        _assign(frame, sign)
    elif sign == ",":
        if not frame.bracket:
            # a, password = "...", "..."
            return
        level = frame.rest
        if frame.label is not _Level.NEVER:
            is_flag = before is not None and before.text.startswith("-")
            sure = is_flag or frame.callee in _LOOKUPS
            level = max(level, frame.label if sure else min(frame.label, _Level.CHOSEN))
            frame.next_part(level)
            frame.is_flag = is_flag
        else:
            frame.next_part(level)
    elif sign == ":":
        if frame.bracket == "{":
            frame.next_part(max(frame.rest, frame.names, frame.label))
            frame.is_empty = False
        elif not frame.bracket and frame.is_block:
            frame.next_part(_Level.NEVER)
            frame.is_block = False
        else:
            frame.in_type = True
    elif not frame.bracket and sign in ("\n", ";"):
        frame.next_part(_Level.NEVER)
        frame.is_block = False


def _assign(frame: _Frame, sign: str) -> None:
    level, name = frame.names, frame.last_name
    if frame.bracket == "(" and sign == "=":
        name = frame.head
        level = _grade(name)
        if name in _VALUE_ARGUMENTS:
            # env("DB_PASSWORD", default="...")
            level = max(level, frame.rest, frame.all_labels, frame.typed)
    elif frame.level is not _Level.NEVER:
        # a = password = "..."
        level = max(level, frame.level)
    frame.next_part(level)
    frame.is_empty = False
    frame.is_login = _CAMEL.sub("_", name).lower() in _LOGIN_NAMES


def _lines_of(text: str, token: Token) -> Iterator[tuple[int, int]]:
    """A string over several lines: each one, and not what separates them."""
    start = token.start
    for line in text[token.start : token.end].split("\n"):
        content = line.strip()
        if content:
            begin = start + line.index(content)
            yield begin, begin + len(content)
        start += len(line) + 1
