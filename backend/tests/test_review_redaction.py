"""Secrets out of a text.

Every key here is invented, and put together when the test runs: a complete one
in this file would (rightly) be stopped by our own commit hook and by GitHub.
"""

import base64
import random
import string
import time
from collections.abc import Callable

import pytest

from app.review.redaction import MAX_LINE_CHARS, Redacted, redact

LETTERS = string.ascii_letters + string.digits
B64 = LETTERS + "+/"


def _made_up(length: int, alphabet: str = LETTERS, seed: int = 1) -> str:
    """Looks random, is always the same, and has every kind of character."""
    random_ = random.Random(seed)  # noqa: S311
    start = [alphabet[0], alphabet[-1], random_.choice("0123456789")]
    return "".join([*start, *random_.choices(alphabet, k=length - 3)])[:length]


def _alnum(length: int, seed: int = 1) -> str:
    return "aB3" + _made_up(length - 3, seed=seed)


UPPER = string.ascii_uppercase + string.digits
LOWER = string.ascii_lowercase + string.digits

KEYS = {
    "github_token": [
        "ghp" + "_" + _alnum(36),
        "ghs" + "_" + _alnum(36),
        "github" + "_pat_" + _alnum(22) + "_" + _alnum(59),
    ],
    "openai_key": [
        "sk" + "-" + _alnum(48),
        "sk" + "-proj-" + _alnum(40) + "_" + _alnum(20) + "-x",
        "sk" + "-ant-api03-" + _alnum(60),
    ],
    "aws_key": ["AKIA" + _made_up(16, UPPER), "ASIA" + _made_up(16, UPPER)],
    "google_key": [
        "AIza" + _alnum(35),
        "GOCSPX" + "-" + _alnum(28),
        "ya29" + "." + _alnum(60),
    ],
    "slack_token": [
        "xoxb" + "-123456789012-" + _alnum(24),
        "xapp" + "-1-A012-" + _alnum(30),
        "https://hooks.slack" + ".com/services/T0AB/B0CD/" + _alnum(24),
    ],
    "jwt": ["eyJ" + _alnum(20) + "." + "eyJ" + _alnum(40) + "." + _alnum(43)],
    "npm_token": ["npm" + "_" + _alnum(36)],
    "stripe_access_key": ["sk" + "_live_" + _alnum(24)],
    "sendgrid_api_key": ["SG" + "." + _alnum(22) + "." + _alnum(43)],
    "gitlab_token": ["glpat" + "-" + _alnum(20)],
    "pypi_token": ["pypi" + "-AgEIcHlwaS5vcmc" + _alnum(80)],
    "telegram_bot_token": ["123456789" + ":" + _alnum(35)],
    "twilio_api_key": ["SK" + _made_up(32, LOWER)],
    "artifactory_credentials": ["AKC" + _alnum(20)],
}


def _key_of(type_: str, index: int = 0) -> str:
    return KEYS[type_][index]


PAIRS = [(type_, key) for type_, keys in KEYS.items() for key in keys]


@pytest.mark.parametrize(
    ("type_", "key"), PAIRS, ids=[f"{t}-{k[:6]}" for t, k in PAIRS]
)
def test_a_key_with_a_known_shape_is_found_wherever_it_stands(
    type_: str, key: str
) -> None:
    for before, after in (
        ("", ""),
        ('x = "', '"'),
        ("# see ", " for more"),
        ("call(a, '", "', b)"),
        ("line\n\t", "\nline"),
    ):
        if type_ == "artifactory_credentials" and "'" in before:
            continue  # Theirs wants a space or a double quote around it.
        result = redact(before + key + after)
        # Of an address, the part in front of the secret one may stay.
        assert result.text.startswith(before)
        assert result.text.endswith(f"[REDACTED:{type_}]{after}")
        assert key[-12:] not in result.text
        assert result.counts == {type_: 1}


def test_a_key_in_a_header() -> None:
    secret = _alnum(30)
    result = redact(f'headers = {{"Authorization": "Bearer {secret}"}}')
    assert (
        result.text == 'headers = {"Authorization": "Bearer [REDACTED:bearer_token]"}'
    )


# --- Private keys ---------------------------------------------------------------------

BEGIN = "-----BEGIN " + "RSA PRIVATE KEY-----"
END = "-----END " + "RSA PRIVATE KEY-----"
BODY = [_made_up(64, B64, seed) for seed in range(8)] + ["Qw3="]


def _without_key(result: Redacted, original: str) -> None:
    for line in BODY:
        assert line not in result.text
    assert result.text.count("\n") == original.count("\n")


@pytest.mark.parametrize(
    "line",
    ["{}", "    {}", '    "{}\\n"', "    b'{}\\n'", '    "{}\\n" +', "# {}", "{}\r"],
)
def test_a_private_key_over_several_lines(line: str) -> None:
    block = [BEGIN, "Proc-Type: 4,ENCRYPTED", "", *BODY, END]
    text = "\n".join(
        ["before = 1", *(line.format(part) for part in block), "after = 2"]
    )
    result = redact(text)

    _without_key(result, text)
    assert "PRIVATE KEY" not in result.text
    assert "ENCRYPTED" not in result.text
    assert result.text.startswith("before = 1\n")
    assert result.text.endswith("\nafter = 2")
    assert set(result.counts) == {"private_key"}


@pytest.mark.parametrize(
    "block",
    [[BEGIN, *BODY], [*BODY, END], BODY[:-1], [*BODY[:3], END, "", BEGIN, *BODY[3:]]],
    ids=["no end", "no begin", "the middle", "two halves"],
)
def test_a_private_key_that_was_cut_off(block: list[str]) -> None:
    text = "\n".join(["def f():", *block, "def g():"])
    result = redact(text)

    _without_key(result, text)
    assert result.text.startswith("def f():\n")
    assert result.text.endswith("\ndef g():")


@pytest.mark.parametrize("kind", ["", "EC ", "OPENSSH ", "DSA ", "ENCRYPTED "])
def test_a_private_key_in_one_string(kind: str) -> None:
    key = "\\n".join(
        [
            f"-----BEGIN {kind}" + "PRIVATE KEY-----",
            *BODY,
            f"-----END {kind}" + "PRIVATE KEY-----",
        ]
    )
    text = f'KEY = "{key}\\n"  # ours'
    result = redact(text)

    _without_key(result, text)
    assert result.text == 'KEY = "[REDACTED:private_key]"  # ours'


def test_pgp_and_putty_keys() -> None:
    pgp = "\n".join(
        ["-----BEGIN PGP " + "PRIVATE KEY BLOCK-----", "Version: 1", "", *BODY]
    )
    putty = "\n".join(
        ["PuTTY-User-Key-File" + "-3: ssh-rsa", "Encryption: none", "Private-Lines: 8"]
        + BODY
    )
    for text in (pgp, putty):
        _without_key(redact(text), text)


def test_code_that_reads_keys_stays() -> None:
    text = (
        f'if line.startswith("{BEGIN}"):\n'
        "    inside = True\n"
        "    return parse(line)\n"
        f'if line == "{END}":\n'
        "    inside = False\n"
    )
    result = redact(text)
    assert result.text == text.replace(BEGIN, "[REDACTED:private_key]").replace(
        END, "[REDACTED:private_key]"
    )


def test_a_public_key_is_none() -> None:
    text = "-----BEGIN " + "CERTIFICATE-----\nabc\n"
    assert redact(text).text == text


# --- Passwords ------------------------------------------------------------------------

PLANTED = "hunter" + "2!x"


@pytest.mark.parametrize(
    "line",
    [
        'password = "{}"',
        "password='{}'",
        'self.db_password: str = "{}"',
        'PASSWORD: Final[str] = "{}"',
        'password = b"{}"',
        'password = ("{}")',
        'password = (\n    "{}"\n)',
        'password = """{}"""',
        "password = '''{}",
        'connect(user="x", password="{}", port=1)',
        'if password == "{}":',
        'if password != "{}":',
        'if (password := "{}"):',
        'config = {{"password": "{}"}}',
        "config['password'] = '{}'",
        'os.environ["DB_PASSWORD"] = "{}"',
        'os.getenv("DB_PASSWORD", "{}")',
        'data.get("password", "{}")',
        'dbPassword = "{}"',
        'password = SecretStr("{}")',
        'password: str = pydantic.Field(default="{}")',
        'client_secret = "{}"',
        'API_KEY = "{}"',
        'passphrase = "{}"',
        'access_token = "{}"',
        'credentials = "{}"',
        'text = \'{{"user": "x", "password": "{}"}}\'',
        'text = "{{\\"password\\": \\"{}\\"}}"',
        # As in a .env file, also in a comment or a longer text.
        "DB_PASSWORD={}",
        "export DB_PASSWORD={}",
        "# DB_PASSWORD={}",
        '"""\nDB_PASSWORD={}\n"""',
        'run("docker -e DB_PASSWORD={} image")',
        # Inside a string.
        'dsn = "host=x password={} user=y"',
        'dsn = "host=x password={}"',
        'url = "https://x/?access_token={}&a=b"',
        'run("mysql --password={} --user=x")',
        'url = "postgresql://user:{}@host/db"',
        "url = 'redis://:{}@host'",
    ],
)
def test_a_password_in_the_code(line: str) -> None:
    text = line.format(PLANTED)
    result = redact(text)

    assert PLANTED not in result.text
    type_ = "url_password" if "://user" in line or "://:" in line else "assignment"
    # Everything around it stays: that it is there is worth a comment.
    assert result.text == line.format(f"[REDACTED:{type_}]")
    assert result.counts == {type_: 1}


@pytest.mark.parametrize(
    "password", ["p@ss" + "w0rd", "a:b@c:" + "d", "x#y&z(;,1" + ")"]
)
def test_no_half_of_a_password_is_left_over(password: str) -> None:
    assert redact(f"DB_PASSWORD={password}").text == "DB_PASSWORD=[REDACTED:assignment]"
    if "#" not in password:
        result = redact(f"postgresql://user:{password}@host/db")
        assert result.text == "postgresql://user:[REDACTED:url_password]@host/db"


SHORT = "hunter" + "2"
LONG = _alnum(32)
OPENING = "pass" + "word"


@pytest.mark.parametrize(
    "line",
    [
        # In comments and strings, without quotes.
        "# password: {}",
        "# DB_PASSWORD = {}",
        "# old db_password={}",
        "# password: '{}'",
        'x = """\ndb:\n  password: {}\n  port: 1\n"""',
        "x = '''\n[db]\npassword = {}\n'''",
        'def f():\n    """Log in.\n\n    Password: {}\n    """',
        # Nothing closes this one: a file that is no Python.
        'x = """\npassword: {}\n',
        'x = "Server=a;User Id=b;Password={};"',
        'x = "Server=a;PASSWORD={};Port=1"',
        'x = "Driver=a;UID=b;PWD={}"',
        'run("mysql --password {} db")',
        'run("curl -u admin:{} http://x")',
        "x = \"curl -H 'X-API-Key: {}'\"",
        # Names with a dash.
        'headers = {{"X-API-Key": "{}"}}',
        'request.add_header("X-Api-Key", "{}")',
        # Defaults.
        'env("DB_PASSWORD", default="{}")',
        'config("DB_PASSWORD", cast=str, default="{}")',
        'parser.add_argument("--password", help="for the db", default="{}")',
        '@click.option("--api-key", "-k", default="{}")',
        'password: str = Field(alias="abc", default="{}")',
        'password: str = Field("{}", min_length=3)',
        # Not directly after the name.
        'password = os.environ.get("X_NAME") or "{}"',
        'password = given if given else "{}"',
        'password += "{}"',
        'password = str("{}")',
        'password = make("{}")',
        'password = \\\n    "{}"',
        'password = """\n{}\n"""',
        'password = (\n    get()\n    or "{}"\n)',
        'def f(a: int, password: str = "{}") -> None:',
        '[("password", "{}")]',
        'run(["x", "--password", "{}"])',
        'setattr(x, "password", "{}")',
        'auth = ("admin", "{}")',
        'get(url, auth=("admin", "{}"))',
        'HTTPBasicAuth("admin", "{}")',
        'client.login("admin", "{}")',
        'set_password("{}")',
        'if "{}" == password:',
        'if "{}" == data["password"]:',
        'if data["password"] == "{}" and x == "abc":',
        'if password in ("{}",):',
        'if x: password = "{}"',
        'passwords = ["{}"]',
        'pw = "{}"',
        'token = "{}"',
        'password = "<{}>"',
        "password = '{{{}}}'",
        # A keyword in the type.
        'password: str | None = os.getenv("X_NAME", "{}")',
        'password: str | None = os.getenv("X_NAME") or "{}"',
        'password: None | str = Field(alias="abc", default="{}")',
        'def f(password: str | None = make() or "{}") -> None:',
        'password: Annotated[str, Field(default="{}")]',
        'def f(password: Annotated[str | None, Field(default="{}")]) -> None:',
        'x: str = typer.Option("{}", "--password", "-p")',
        'x = password or "{}"',
        'x = os.getenv("DB_PASSWORD") or "{}"',
        # Other languages inside a string.
        "x = \"CREATE USER a WITH PASSWORD '{}'\"",
        "x = \"create user a identified by '{}'\"",
        "x = \"CREATE USER a IDENTIFIED WITH some_plugin BY '{}'\"",
        'x = "ALTER USER a PASSWORD \\"{}\\""',
        'x = """\n- name: DB_PASSWORD\n  value: {}\n- name: X\n  value: abc9\n"""',
        'x = """\n- name: DB_PASSWORD\n  value: "{}"\n"""',
        'x = \'{{"name": "DB_PASSWORD", "value": "{}"}}\'',
        'password = f"{}{{x}}"',
    ],
)
def test_a_password_however_it_is_given(line: str) -> None:
    text = line.format(SHORT)
    result = redact(text)

    assert SHORT not in result.text
    mark = "[REDACTED:assignment]"
    hidden = text.replace(f"<{SHORT}>", SHORT).replace(f"{{{SHORT}}}", SHORT)
    hidden = hidden.replace(SHORT + "{x}", SHORT)
    assert result.text == hidden.replace(SHORT, mark)
    assert result.counts == {"assignment": 1}


@pytest.mark.parametrize(
    ("line", "pieces"),
    [
        ('password = (\n    "{}"\n    "{}"\n)', 2),
        ('user, password = "{}", "{}"', 2),
        ('password = """{}\n\n  {}"""', 2),
        ('password = "{}" + "{}"', 2),
        ('password: str | None = (\n    "{}"\n    "{}"\n)', 2),
        ('a = password = "{}"; x = "abc"', 1),
    ],
)
def test_every_piece_of_a_password(line: str, pieces: int) -> None:
    result = redact(line.format(*[SHORT] * pieces))
    assert result.text == line.format(*["[REDACTED:assignment]"] * pieces)


@pytest.mark.parametrize("line", ['"""\npassword={}\n"""', "# DB_PASSWORD={}"])
def test_letters_only_if_nothing_else_is_on_the_line(line: str) -> None:
    assert redact(line.format("sesame")).text == line.format("[REDACTED:assignment]")


@pytest.mark.parametrize(
    "line", ["# api_key: {}", "# key = {}", '"""\naws_secret_access_key = {}\n"""']
)
def test_a_long_key_without_quotes(line: str) -> None:
    assert redact(line.format(LONG)).text == line.format("[REDACTED:assignment]")


@pytest.mark.parametrize(
    ("line", "type_"),
    [
        ('{{"Authorization": "Basic {}"}}', "authorization"),
        ('{{"Authorization": "Token {}"}}', "authorization"),
        ('{{"Authorization": "ApiKey {}"}}', "authorization"),
        ('{{"Authorization": "{}"}}', "authorization"),
        ("run(\"curl -H 'Authorization: Basic {}'\")", "authorization"),
        ('x = "Basic {}"', "authorization"),
        ('x = "Bearer {}"', "bearer_token"),
    ],
)
def test_what_is_sent_to_log_in(line: str, type_: str) -> None:
    assert redact(line.format(LONG)).text == line.format(f"[REDACTED:{type_}]")


def test_a_bearer_token_does_not_need_a_digit() -> None:
    assert redact("Bearer " + "abcdefgh" * 3).text == "Bearer [REDACTED:bearer_token]"


@pytest.mark.parametrize(
    ("address", "hidden"),
    [
        ("postgres://u:{}@h/d", "ab/" + SHORT),
        ("postgres://u:{}@h/d", "ab#" + SHORT),
        ("postgres://u:{}@h/d", "ab?" + SHORT),
        ("https://{}@github.com/x", LONG),
        ("https://{}:" + "x-oauth-basic@github.com/x", LONG),
    ],
)
def test_an_address_with_a_secret(address: str, hidden: str) -> None:
    result = redact(f'x = "{address.format(hidden)}"')
    expected = address.format("[REDACTED:url_password]")
    expected = expected.replace("x-oauth-basic", "[REDACTED:url_password]")
    assert result.text == f'x = "{expected}"'


@pytest.mark.parametrize("separator", ["\r", "\t", "\f", "\x85", "\u2028", "\\\\n"])
def test_a_private_key_with_other_line_ends(separator: str) -> None:
    text = "x = '" + separator.join([BEGIN, *BODY, END]) + "'"
    result = redact(text)
    _without_key(result, text)
    assert result.text == "x = '[REDACTED:private_key]'"


def test_a_private_key_in_json_in_a_string() -> None:
    inner = "\\\\n".join([BEGIN, *BODY, END])
    text = f'x = "{{\\"private_key\\": \\"{inner}\\\\n\\", \\"a\\": 1}}"'
    result = redact(text)
    _without_key(result, text)
    assert result.text.endswith('\\"a\\": 1}"')


def test_the_last_line_of_a_key_together_with_its_end() -> None:
    lines = [f'    "{line}\\n"' for line in [BEGIN, *BODY[:-2]]]
    text = "\n".join(["k = (", *lines, f'    "{BODY[-2]}\\n{END}"', ")"])
    _without_key(redact(text), text)
    # Without the lines before.
    assert BODY[0] not in redact(f'x = "{BODY[0]}\\n{END}"').text


def test_a_private_key_that_is_added_up() -> None:
    text = "\n".join(f'k += "{line}\\n"' for line in [BEGIN, *BODY, END])
    _without_key(redact(text), text)


def test_a_private_key_in_base64() -> None:
    encoded = base64.b64encode("\n".join([BEGIN, *BODY, END]).encode()).decode()
    assert redact(f"# K={encoded}").text == "# K=[REDACTED:private_key]"


@pytest.mark.parametrize(
    "invisible", ["\u200b", "\u2060", "\ufeff", "\ufe0f", "\u00ad"]
)
def test_what_the_eye_does_not_see_does_not_hide_a_key(invisible: str) -> None:
    key = _key_of("github_token")
    text = f'é = "{key[:9]}{invisible}{key[9:]}"  # {invisible}é'
    assert redact(text).text == f'é = "[REDACTED:github_token]"  # {invisible}é'
    name = OPENING[:3] + invisible + OPENING[3:]
    assert redact(f'{name} = "{SHORT}"').text == f'{name} = "[REDACTED:assignment]"'


@pytest.mark.parametrize("letter", ["\u0430", "\uff41", "\U0001d41a"])
def test_a_name_in_letters_that_only_look_like_ours(letter: str) -> None:
    name = OPENING.replace("a", letter)
    assert redact(f'{name} = "{SHORT}"').text == f'{name} = "[REDACTED:assignment]"'


ORDINARY_CODE = [
    "password: str | None = None",
    'password: str | None = Field(alias="a1b2", default=None)',
    'x: Annotated[str, Field(default="a1b2")]',
    'if password or x == "a1b2": pass',
    'if password or "a1b2" in x: pass',
    'x = name or "a1b2"',
    'x = typer.Option("a1b2", "--name")',
    '"""\nf(\n    password=password\n    secret=self.value\n    token=None\n)\n"""',
    """x = "ALTER USER a PASSWORD '%s'" """,
    'x = """\n- name: DB_HOST\n  value: db1\n"""',
    "token_count = 5",
    'token_count: int = Field(default=5, description="How many of 2 kinds")',
    "# password = get_password()",
    "# password: the one the user typed",
    "# password: str = settings.password",
    '"""\nArgs:\n    password: The password.\n    token (str): 1 of 2.\n"""',
    'log("password: %s", x)',
    'log(f"password={password}")',
    'help = "use --password to set it"',
    'secret = value.encode("utf-8")',
    'password = read("x.txt", encoding="utf-8")',
    'password = get_secret("prod/db1")',
    'password = re.compile("[a-z0-9]+")',
    'parser.add_argument("--password", help="The 1st password", type=str)',
    'parser.add_argument("--password", "-p2")',
    'columns = [("password", String(255)), ("name", "abc")]',
    'if kind == "password" and x == "a1b2": pass',
    'if password and x == "a1b2": pass',
    'if password == other and x == "a1b2": pass',
    'connect(password=password, host="db1.local", name="a1b2")',
    'f(data["password"], "a1b2")',
    'x = {"password": password, "host": "db1.local"}',
    'password = other; x = "a1b2"',
    "x: int = 3",
    'if x: y = "a1b2"',
    'auth = ("admin", password)',
    "a = b[1:2] == c <= d; b -= 1",
    'foo(x)("a1b2")',
    ") ] }",
    "# token: basic authentication",
    'x = "ssh://git@github.com/x"',
    "# Authorization: bearer",
    'run("curl -u admin:$PASSWORD http://x")',
    "password = get_password()",
    "password = os.environ['DB_PASSWORD']",
    'password = os.environ.get("DB_PASSWORD")',
    'password = os.getenv("DB_PASSWORD", "")',
    'password = getpass("Password: ")',
    'password = request.form["password"]',
    "password = settings.postgres_password.get_secret_value()",
    "password: str",
    "password: SecretStr",
    "def login(user: str, password: str) -> None:",
    "connect(user=user, password=password)",
    "    password=password,",
    "    password=settings.password,",
    "PASSWORD=settings.PASSWORD",
    "password=password",
    "PASSWORD=get_password()",
    'password = ""',
    "password = None",
    'password = "***"',
    'password = f"{prefix}{number}"',
    'password = "${DB_PASSWORD}"',
    'password = "$DB_PASSWORD"',
    'password = "%(password)s"',
    'password = "<password>"',
    "if password == other.password:",
    'if password: print("hello you")',
    'if kind == "password": pass',
    'fields = ["password", "username"]',
    "PASSWORD_FIELD = " + '"password_field"',
    "PASSWORD_MIN_LENGTH=12",
    'TOKEN_URL = "https://example.com/oauth/token"',
    'token_type = "bearer"',
    'token = "NUMBER"',
    'key = "user-profile"',
    'data = {"key": "value", "token": next_token}',
    "MAX_TOKENS=4096",
    'url = f"postgresql://{user}:{password}@{host}/db"',
    'url = "http://localhost:8000/a@b"',
    'pattern = r"gh[pousr]_[A-Za-z0-9]{36}"',
    'name = "task-force-for-the-big-release"',
    'css = "sk-loading-spinner-container-wide"',
    "class APConfigurationLoaderFactory:",
    'path = "app/api/v1/repositories/settings/index"',
    'ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"',
    'DIGITS = "0123456789abcdef"',
    'uid = "12345678-1234-5678-1234-567812345678"',
    'color = "#a1b2c3"',
    "    WebhookRepositoryVulnerabilityAlertV2CreatedPropRepository,",
    "total = a[1] + b[2] * 3 / 4",
    "@pytest.mark.parametrize('a', [1, 2])",
    'message = "The password must have at least eight characters"',
    "from app.auth.session_tokens import csrf_token_for, new_session_token",
]


@pytest.mark.parametrize("line", ORDINARY_CODE)
def test_ordinary_code_stays(line: str) -> None:
    result = redact(line)
    assert result.text == line
    assert result.counts == {}


@pytest.mark.parametrize("name", ["token", "key", "salt", "password_hint"])
def test_a_name_that_is_often_harmless_needs_a_value_that_is_not(name: str) -> None:
    assert redact(f'{name} = "a-plain-word-of-length"').counts == {}
    random_looking = "a7-" + _made_up(20, LOWER)
    assert redact(f'{name} = "{random_looking}"').counts == {"assignment": 1}


@pytest.mark.parametrize(
    "value", [_alnum(40), _made_up(44, B64), "a1" + _made_up(38, "0123456789abcdef")]
)
def test_a_random_string_under_a_harmless_name(value: str) -> None:
    result = redact(f'x = "{value}"')
    assert result.text == 'x = "[REDACTED:high_entropy]"'


# --- All together ---------------------------------------------------------------------


def test_what_overlaps_becomes_one_mark_with_the_most_telling_name() -> None:
    key = _key_of("github_token")
    text = f'password = "{key} and more"; url = "https://x:{key}@h"'
    result = redact(text)

    assert key[4:] not in result.text
    assert result.text == (
        'password = "[REDACTED:github_token]"; url = "https://x:[REDACTED:github_token]@h"'
    )
    assert result.counts == {"github_token": 2}


def test_two_secrets_next_to_each_other() -> None:
    first, second = _key_of("aws_key"), _key_of("google_key")
    result = redact(f"{first} {second}")
    assert result.text == "[REDACTED:aws_key] [REDACTED:google_key]"


def test_a_second_time_changes_nothing() -> None:
    text = "\n".join([*(f'password = "{key}"' for _, key in PAIRS), BEGIN, *BODY])
    once = redact(text)
    twice = redact(once.text)
    assert twice.text == once.text
    assert twice.counts == {}


def test_a_line_nobody_wrote_by_hand_is_left_out() -> None:
    fits = "x" * MAX_LINE_CHARS
    result = redact(f"a\n{fits}\n{fits}x\nb")
    assert result.text == f"a\n{fits}\n[REDACTED:long_line]\nb"
    assert result.counts == {"long_line": 1}


def test_the_result_shows_no_text() -> None:
    assert repr(redact("x = 1")) == "Redacted(counts=mappingproxy({}))"


def test_lines_stay_lines_and_no_planted_key_survives() -> None:
    random_ = random.Random(54)  # noqa: S311
    single = [line for line in ORDINARY_CODE if '"""' not in line and line != ") ] }"]
    for _ in range(300):
        lines: list[str] = []
        planted: list[str] = []
        for _ in range(random_.randrange(1, 12)):
            if random_.random() < 0.5:
                lines.append(random_.choice(single))
                continue
            key = random_.choice(PAIRS)[1]
            planted.append(key)
            lines.append(
                f'{random_.choice("abc")} = "{key}"' + random_.choice(["", "\r"])
            )
        text = "\n".join(lines)
        result = redact(text)
        assert result.text.count("\n") == text.count("\n")
        for key in planted:
            assert key[-12:] not in result.text
        # The harmless lines are not touched by what stands next to them.
        for before, after in zip(lines, result.text.split("\n"), strict=False):
            if "REDACTED" not in after:
                assert before == after


HOSTILE: dict[str, Callable[[int], str]] = {
    "one word": lambda n: "password" * (n // 8),
    "words": lambda n: "password " * (n // 9),
    "assignments": lambda n: "password=" * (n // 9),
    "open quotes": lambda n: "password=\"a='" * (n // 13),
    "quotes": lambda n: "\"'" * (n // 2),
    "backslashes": lambda n: 'password="' + "\\" * n,
    "spaces": lambda n: "password" + " " * n,
    "spaces after a sign": lambda n: ("password = (" + " " * 90) * (n // 102),
    "annotations": lambda n: "password: a " * (n // 12),
    "begins": lambda n: "-----BEGIN " * (n // 11),
    "begin lines": lambda n: (BEGIN + "\n") * (n // 32),
    "end lines after a body": lambda n: ("abc\n" * 50 + END + "\n") * (n // 230),
    "jwt": lambda n: "eyJ" * (n // 3),
    "jwt parts": lambda n: "-eyJaaaaaa." * (n // 11),
    "dashes": lambda n: "a-" * (n // 2),
    "sk": lambda n: "sk-" * (n // 3),
    "urls": lambda n: "://a:" * (n // 5),
    "braces": lambda n: 'password="' + "{" * n + '"',
    "base64": lambda n: "aB3/" * (n // 4),
    "digits": lambda n: "1" * n,
    "gitlab": lambda n: "glagent-" * (n // 8),
    "bearer": lambda n: "bearer " * (n // 7),
    "brackets": lambda n: 'get("' * (n // 5),
    "escaped quotes": lambda n: '"' + '\\"' * (n // 2),
    "open triple quotes": lambda n: '\\"""' * (n // 4),
    "open brackets": lambda n: "(" * n,
    "dictionaries": lambda n: '{"password":' * (n // 12),
    "pairs": lambda n: '("password","' * (n // 13),
    "comparisons": lambda n: ('"a1b2"==' + OPENING + "==") * (n // 18),
    "sql": lambda n: "#" + "identified password " * (n // 20),
    "names": lambda n: '"name: a\\n' * (n // 10),
    "choices": lambda n: 'password or "a" ' * (n // 16),
    "options": lambda n: 'option("a1b2","--password"' * (n // 26),
    "comments": lambda n: "#password: a-" * (n // 13),
    "semicolons": lambda n: "#password=" + "a;b c" * (n // 5),
    "before an end": lambda n: "a" * (n - 99) + END,
    "ends": lambda n: ("ab " + END) * (n // 33),
    "invisible": lambda n: "a\u200b" * (n // 2),
    "user flags": lambda n: "#-u a:" * (n // 6),
    "authorizations": lambda n: "authorization: " * (n // 15),
    "empty lines": lambda n: "\n" * n,
}


@pytest.mark.parametrize(
    "line",
    [
        "password: {}",
        "  - db_password: {}",
        "spring.datasource.password={}",
        "password = '{}'",
        'password: "{}"',
        "ENV DB_PASSWORD {}".replace(" {}", "={}"),
        "export db_password={}\r",
        "<password>{}</password>",
        '<password kind="a">{}</password>',
        '{{"password": "{}"}}',
        "- name: DB_PASSWORD\n  value: {}",
    ],
)
@pytest.mark.parametrize("value", ["sesame", SHORT])
def test_a_password_in_a_file_that_is_no_python(line: str, value: str) -> None:
    result = redact(f"a: 1\n{line.format(value)}\nb: 2", is_python=False)
    assert result.text == f"a: 1\n{line.format('[REDACTED:assignment]')}\nb: 2"


@pytest.mark.parametrize(
    "line", ["password: open sesame now", "password: open sesame now\r"]
)
def test_there_it_may_have_several_words(line: str) -> None:
    hidden = line.replace("open sesame now", "[REDACTED:assignment]")
    assert redact(line, is_python=False).text == hidden
    # In Python this is an annotation, or not even that.
    assert redact(line).text == line


@pytest.mark.parametrize(
    "line",
    ["name: sesame", "password: ${DB_PASSWORD}", "password:", "<name>sesame</name>"],
)
def test_ordinary_settings_stay(line: str) -> None:
    assert redact(line, is_python=False).text == line


@pytest.mark.parametrize("shape", HOSTILE)
@pytest.mark.parametrize("split", [True, False], ids=["lines", "one line"])
def test_no_text_takes_long(shape: str, split: bool) -> None:
    """300,000 characters. With time that grows with the square, one of these
    would take minutes; the limit leaves room for a slow machine."""
    text = HOSTILE[shape](300_000)
    if split:
        width = MAX_LINE_CHARS
        text = "\n".join(text[at : at + width] for at in range(0, len(text), width))
    for is_python in (True, False):
        started = time.perf_counter()
        redact(text, is_python=is_python)
        assert time.perf_counter() - started < 10
