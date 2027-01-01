"""Job serialisation, the worker entry point, the manual check command and
the layer guards for the webhook code."""

import ast
import http.server
import json
import pickle
import threading
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.api.paths import ADMIN_PATH_PREFIX
from app.core.body_limit import MAX_BODY_BYTES, BodyLimitMiddleware
from app.core.config import Settings
from app.github import webhook_check
from app.github.token_cache import InstallationTokenCache
from app.github.webhook_check import Answer
from app.github.webhook_events import HANDLED_EVENTS
from app.github.webhook_signature import SIGNATURE_HEADER, verify_signature
from app.jobs import worker as worker_module
from app.jobs.queue import (
    ACCESS_DISPATCH_JOB_NAME,
    ACCESS_SYNC_JOB_NAME,
    BUDGET_CLEAN_UP_JOB_NAME,
    CODE_PURGE_JOB_NAME,
    QUOTA_NOTICE_JOB_NAME,
    RECOVERY_JOB_NAME,
    REVIEW_JOB_NAME,
    REVIEW_QUEUE,
    REVIEW_RECOVERY_JOB_NAME,
    SESSION_PURGE_JOB_NAME,
    WEBHOOK_JOB_NAME,
    deserialize_job,
    redis_settings_from,
    serialize_job,
)
from app.jobs.review_worker import build_review_worker
from app.jobs.worker import MAX_PARALLEL_JOBS, build_worker
from app.main import create_app
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.review_quota import QuotaDefaults
from app.services.run_processing import MAX_AT_ONCE, RUN_TIMEOUT, STUCK_AFTER
from app.services.webhook_processing import build_handlers
from support.webhooks import WEBHOOK_SECRET

SettingsFactory = Callable[..., Settings]

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"
ENV_EXAMPLE = BACKEND_DIR.parent / ".env.example"


# --- Job serialisation -------------------------------------------------------


def test_jobs_are_serialised_as_json() -> None:
    job: dict[str, Any] = {
        "t": None,
        "f": WEBHOOK_JOB_NAME,
        "a": ["72d3162e-cc78-11e3-81ab-4c9367dc0958"],
        "k": {},
    }

    raw = serialize_job(job)

    assert json.loads(raw) == job
    assert deserialize_job(raw) == job


def test_pickled_job_is_refused() -> None:
    # arq's default format. Loading a pickle runs code chosen by its author,
    # so the worker must not accept one.
    pickled = pickle.dumps({"f": WEBHOOK_JOB_NAME, "a": (), "k": {}})

    with pytest.raises(ValueError):
        deserialize_job(pickled)


@pytest.mark.parametrize("raw", [b"[1, 2]", b'"text"', b"null", b"not json"])
def test_job_that_is_not_a_json_object_is_refused(raw: bytes) -> None:
    with pytest.raises(ValueError):
        deserialize_job(raw)


def test_job_that_cannot_be_json_is_refused_when_queued() -> None:
    # Bytes, objects or exceptions cannot slip into a job by accident.
    with pytest.raises(TypeError):
        serialize_job({"a": [b"raw bytes"]})


# --- Worker ------------------------------------------------------------------


async def test_worker_is_built_from_the_settings(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings(redis_host="127.0.0.1", redis_port=56380)

    worker = build_worker(settings, burst=True)

    assert list(worker.functions) == [
        WEBHOOK_JOB_NAME,
        ACCESS_SYNC_JOB_NAME,
        QUOTA_NOTICE_JOB_NAME,
        RECOVERY_JOB_NAME,
        ACCESS_DISPATCH_JOB_NAME,
        SESSION_PURGE_JOB_NAME,
        CODE_PURGE_JOB_NAME,
    ]
    notice = worker.functions[QUOTA_NOTICE_JOB_NAME]
    # A comment is never tried twice: the first may have been posted.
    assert (notice.max_tries, notice.timeout_s, notice.keep_result_s) == (1, 60, 0)
    function = worker.functions[WEBHOOK_JOB_NAME]
    # Results are never kept, and a job cannot run forever.
    assert function.keep_result_s == 0
    assert worker.keep_result_s == 0
    assert function.timeout_s == 60
    # The queue never repeats a job by itself: retries are decided by the
    # delivery's row in PostgreSQL.
    assert function.max_tries == 1
    assert worker.max_tries == 1
    assert worker.max_jobs == MAX_PARALLEL_JOBS
    assert worker.burst is True
    # The same JSON format on both sides of the queue.
    assert worker.job_serializer is serialize_job
    assert worker.job_deserializer is deserialize_job
    redis_settings = worker.redis_settings
    assert redis_settings is not None
    assert (redis_settings.host, redis_settings.port) == ("127.0.0.1", 56380)


def test_worker_redis_settings_do_not_show_the_password(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()
    redis_settings = redis_settings_from(settings)

    assert redis_settings.password == settings.redis_password.get_secret_value()
    assert redis_settings.port == settings.redis_port


def test_worker_entry_point_runs_the_worker_and_survives_ctrl_c(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[str] = []

    class _Worker:
        def run(self) -> None:
            runs.append("run")
            raise KeyboardInterrupt

    monkeypatch.setattr(worker_module, "get_settings", lambda: make_settings())
    monkeypatch.setattr(worker_module, "build_worker", lambda settings: _Worker())

    worker_module.main()  # must not raise

    assert runs == ["run"]


def test_reviews_and_the_budget_have_a_worker_of_their_own(
    make_settings: SettingsFactory,
) -> None:
    webhooks = build_worker(make_settings(), burst=True)
    worker = build_review_worker(make_settings(), burst=True)

    assert list(worker.functions) == [
        REVIEW_JOB_NAME,
        REVIEW_RECOVERY_JOB_NAME,
        BUDGET_CLEAN_UP_JOB_NAME,
    ]
    assert not set(worker.functions) & set(webhooks.functions)
    assert worker.queue_name == REVIEW_QUEUE != webhooks.queue_name
    # Whatever it is doing, there is room for the two sweeps.
    assert worker.max_jobs == MAX_AT_ONCE + 2
    assert worker.job_serializer is serialize_job
    assert worker.job_deserializer is deserialize_job
    review = worker.functions[REVIEW_JOB_NAME]
    # A failed review may have cost money. And it ends itself before this does.
    assert (review.max_tries, review.keep_result_s) == (1, 0)
    assert RUN_TIMEOUT.total_seconds() < (review.timeout_s or 0)
    assert (review.timeout_s or 0) < STUCK_AFTER.total_seconds()
    # What a crashed worker left open is found right after the restart.
    for job, second in zip(worker.cron_jobs, (15, 45), strict=True):
        assert (job.run_at_startup, job.second, job.minute) == (True, second, None)
        assert (job.unique, job.max_tries) == (True, 1)
    # arq blocks the job of a killed worker for as long as the longest may take.
    # Webhooks must not wait for the time of a review.
    assert webhooks.in_progress_timeout_s < 200


def test_worker_sweeps_at_startup_and_then_every_minute(
    make_settings: SettingsFactory,
) -> None:
    worker = build_worker(make_settings(), burst=True)

    sweep, dispatch, purge, code = worker.cron_jobs
    assert sweep.name == RECOVERY_JOB_NAME
    assert dispatch.name == ACCESS_DISPATCH_JOB_NAME
    assert purge.name == SESSION_PURGE_JOB_NAME
    # Once an hour what quotes code is deleted, if it is older than 30 days.
    assert (code.name, code.minute) == (CODE_PURGE_JOB_NAME, 47)
    # Without the run at startup, deliveries left behind by a crash would
    # wait up to a minute after every restart.
    assert sweep.run_at_startup is True
    assert sweep.second == 0
    assert (sweep.minute, sweep.hour, sweep.day, sweep.month) == (None,) * 4
    # With several workers, one of them runs each sweep.
    assert sweep.unique is True
    assert sweep.max_tries == 1
    assert sweep.keep_result_s == 0


def test_every_event_the_api_records_has_a_handler_and_no_other_does() -> None:
    handlers = build_handlers(
        InstallationSyncService(InstallationTokenCache(None)),  # type: ignore[arg-type]
        PullRequestIntake(text_version="v1", quota=QuotaDefaults(10, 30)),
    )

    assert set(handlers) == HANDLED_EVENTS


# --- The manual check command ------------------------------------------------


Request = tuple[bytes, dict[str, str]]


def _server(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    answers: list[Answer | Exception],
) -> list[Request]:
    """Replace the HTTP call of the check with scripted answers."""
    requests: list[Request] = []
    remaining = list(answers)

    def fake_post(used: Settings, body: bytes, headers: dict[str, str]) -> Answer:
        requests.append((body, headers))
        answer = remaining.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(webhook_check, "get_settings", lambda: settings)
    monkeypatch.setattr(webhook_check, "post", fake_post)
    return requests


GOOD_ANSWERS: list[Answer | Exception] = [
    Answer(202, "pong"),
    Answer(202, "accepted"),
    Answer(202, "duplicate"),
    Answer(202, "ignored"),
    Answer(401, None),
    Answer(401, None),
    Answer(400, None),
    Answer(413, None),
]


def test_check_passes_and_prints_no_secret_and_no_signature(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = make_settings(
        github_webhook_secret=WEBHOOK_SECRET, webhook_max_body_bytes=2048
    )
    requests = _server(monkeypatch, settings, list(GOOD_ANSWERS))

    assert webhook_check.run() == 0

    printed = capsys.readouterr().out
    assert printed.count("PASS") == 8
    assert "FAIL" not in printed
    assert "All 8 checks passed" in printed
    assert WEBHOOK_SECRET not in printed
    for _, headers in requests:
        assert headers.get(SIGNATURE_HEADER, "none") not in printed


def test_check_sends_what_it_claims_to_send(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(
        github_webhook_secret=WEBHOOK_SECRET, webhook_max_body_bytes=2048
    )
    requests = _server(monkeypatch, settings, list(GOOD_ANSWERS))
    secret = WEBHOOK_SECRET.encode()

    webhook_check.run()

    def valid(index: int) -> bool:
        body, headers = requests[index]
        return verify_signature(secret, body, headers.get(SIGNATURE_HEADER))

    # Requests 1-4 carry a correct signature.
    assert [valid(index) for index in range(4)] == [True] * 4
    # 2 and 3 are the same delivery; the others have ids of their own.
    ids = [headers.get("X-GitHub-Delivery") for _, headers in requests]
    assert ids[1] == ids[2]
    assert len(set(ids[:2] + ids[3:6])) == 5
    # 5: body differs from what was signed. 6: no signature at all.
    assert valid(4) is False
    assert SIGNATURE_HEADER not in requests[5][1]
    # 7: no delivery id. 8: one byte more than the limit.
    assert "X-GitHub-Delivery" not in requests[6][1]
    assert len(requests[7][0]) == 2049
    # The synthetic payload names itself and asks for nothing real.
    assert json.loads(requests[1][0]) == {
        "action": "codesage_synthetic_check",
        "zen": "synthetic CodeSage check",
    }


def test_check_reports_a_wrong_answer(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = make_settings(github_webhook_secret=WEBHOOK_SECRET)
    answers = list(GOOD_ANSWERS)
    # A server that accepts a tampered body.
    answers[4] = Answer(202, "accepted")
    _server(monkeypatch, settings, answers)

    assert webhook_check.run() == 4

    printed = capsys.readouterr().out
    assert "5. FAIL  body changed after signing: 202 accepted" in printed
    assert "1 of 8 checks failed" in printed


def test_check_explains_when_the_api_is_not_running(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = make_settings(github_webhook_secret=WEBHOOK_SECRET)
    _server(monkeypatch, settings, [ConnectionRefusedError()])

    assert webhook_check.run() == 3

    assert "uv run poe dev" in capsys.readouterr().out


def test_check_accepts_a_connection_closed_on_the_oversized_request(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(github_webhook_secret=WEBHOOK_SECRET)
    answers = list(GOOD_ANSWERS)
    answers[7] = ConnectionResetError()
    _server(monkeypatch, settings, answers)

    assert webhook_check.run() == 0


def test_check_explains_a_missing_secret(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(webhook_check, "get_settings", lambda: make_settings())

    assert webhook_check.run() == 2

    assert "GITHUB_WEBHOOK_SECRET is not set" in capsys.readouterr().out


def test_check_reports_invalid_settings_without_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "p" * 32)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "short-recognisable-value")

    assert webhook_check.run() == 1

    printed = capsys.readouterr().out
    assert "github_webhook_secret" in printed
    assert "short-recognisable-value" not in printed


class _Echo(http.server.BaseHTTPRequestHandler):
    """Answers every POST with a fixed status and body, and records it."""

    answer: tuple[int, bytes] = (202, b'{"status": "accepted"}')
    seen: list[tuple[str, bytes, str | None]]

    def do_POST(self) -> None:  # noqa: N802 - the name http.server expects
        length = int(self.headers.get("Content-Length", "0"))
        self.seen.append(
            (self.path, self.rfile.read(length), self.headers.get("X-GitHub-Event"))
        )
        status, body = self.answer
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((202, b'{"status": "accepted"}'), Answer(202, "accepted")),
        ((401, b'{"error": {"code": "unauthorized"}}'), Answer(401, None)),
        ((502, b"<html>bad gateway</html>"), Answer(502, None)),
        ((200, b"[1, 2]"), Answer(200, None)),
    ],
)
def test_post_sends_to_this_machine_and_reads_the_answer(
    make_settings: SettingsFactory, answer: tuple[int, bytes], expected: Answer
) -> None:
    # A real socket on 127.0.0.1 with a port the system picks; nothing
    # leaves the machine.
    seen: list[tuple[str, bytes, str | None]] = []
    handler = type("Handler", (_Echo,), {"answer": answer, "seen": seen})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        settings = make_settings(api_port=server.server_address[1])

        got = webhook_check.post(settings, b'{"zen": 1}', {"X-GitHub-Event": "ping"})
    finally:
        thread.join(timeout=5)
        server.server_close()

    assert got == expected
    assert seen == [("/webhooks/github", b'{"zen": 1}', "ping")]


def test_check_always_talks_to_this_machine() -> None:
    path = SOURCE_DIR / "github" / "webhook_check.py"
    source = path.read_text(encoding="utf-8")

    assert '"127.0.0.1"' in source
    assert "api.github.com" not in source
    assert "https" not in source


def test_check_main_exits_with_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhook_check, "run", lambda: 4)

    with pytest.raises(SystemExit) as caught:
        webhook_check.main()

    assert caught.value.code == 4


# --- Documentation and tasks -------------------------------------------------


def test_env_example_documents_the_webhook_settings() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    # Empty on purpose: the secret exists only in .env and at GitHub.
    assert "GITHUB_WEBHOOK_SECRET=" in lines
    assert "WEBHOOK_MAX_BODY_BYTES=1048576" in lines


def test_poe_tasks_for_the_worker_and_the_check_exist() -> None:
    text = (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
    tasks = tomllib.loads(text)["tool"]["poe"]["tasks"]

    assert tasks["worker"]["cmd"] == "python -m app.jobs.worker"
    assert tasks["review-worker"]["cmd"] == "python -m app.jobs.review_worker"
    assert tasks["sandbox-worker"]["cmd"] == "python -m app.jobs.sandbox_worker"
    assert tasks["webhook-check"]["cmd"] == "python -m app.github.webhook_check"
    assert tasks["deliveries"]["cmd"] == "python -m app.cli.deliveries"


# --- Layer guards ------------------------------------------------------------


def _imports(path: Path) -> set[str]:
    """Every module a file imports, as dotted names."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def _top_level(names: set[str]) -> set[str]:
    return {name.split(".")[0] for name in names}


def test_only_the_jobs_package_imports_arq() -> None:
    offenders = [
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "jobs" not in path.relative_to(SOURCE_DIR).parts
        and "arq" in _top_level(_imports(path))
    ]

    assert offenders == []


def test_webhook_route_touches_no_redis_no_queue_and_no_json() -> None:
    route = SOURCE_DIR / "api" / "routes" / "webhooks.py"
    imported = _imports(route)

    # The route moves bytes; verifying, parsing, storing and queueing belong
    # to the service.
    assert not _top_level(imported) & {"redis", "arq", "json", "hmac", "hashlib"}
    assert not [name for name in imported if name.startswith("app.jobs")]
    assert "app.services.webhooks" in imported
    # No body model and no `request.json()`: FastAPI must not parse the body.
    source = route.read_text(encoding="utf-8")
    assert "Body(" not in source
    assert ".json()" not in source
    assert "read_limited_body" in source


async def test_no_code_reads_a_request_body_without_a_limit(
    make_settings: SettingsFactory,
) -> None:
    """One place reads a whole body: the admin routes, after the check who it is. It is
    behind the middleware that counts every body, and this proves that it is."""
    offenders = [
        path.relative_to(SOURCE_DIR).as_posix()
        for path in (SOURCE_DIR / "api").rglob("*.py")
        for _ in range(path.read_text(encoding="utf-8").count("request.body()"))
    ]

    assert offenders == ["api/routes/admin.py"]
    app = create_app(make_settings())
    counting: Any = BodyLimitMiddleware
    limits: list[Any] = [
        middleware.kwargs
        for middleware in app.user_middleware
        if middleware.cls is counting
    ]
    # With the normal limit, and only the webhook counts for itself.
    assert limits == [{"counted_elsewhere": {"/webhooks/github"}}]
    assert not any(
        path.startswith(ADMIN_PATH_PREFIX) for path in limits[0]["counted_elsewhere"]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        answer = await client.put(
            f"{ADMIN_PATH_PREFIX}switches/ai", content=b" " * (MAX_BODY_BYTES + 1)
        )
    assert answer.status_code == 413


def test_signature_is_checked_before_the_body_is_parsed() -> None:
    # The order inside the service, read from its source: the call to
    # verify_signature comes before the call to the JSON parser.
    source = (SOURCE_DIR / "services" / "webhooks.py").read_text(encoding="utf-8")
    start = source.index("async def receive")
    receive = source[start : source.index("def _parse_object")]

    assert receive.index("verify_signature(") < receive.index("_parse_object(")
    assert receive.index("verify_signature(") < receive.index("valid_delivery_id(")
    # And nothing is recorded or queued before the body was parsed.
    assert receive.index("_parse_object(") < receive.index("self._intake.record(")
    assert receive.index("self._intake.record(") < receive.index("enqueue_webhook(")


def test_webhook_code_never_logs_payload_or_body_values() -> None:
    # Log calls in the webhook modules pass ids, names, sizes and outcomes.
    forbidden = ("payload=", "raw_body=", "body=", "signature=", "secret=")
    for relative in (
        "services/webhooks.py",
        "services/webhook_deliveries.py",
        "services/webhook_processing.py",
        "repositories/webhook_deliveries.py",
        "services/pull_requests.py",
        "services/pull_reader.py",
        "services/quota_notice.py",
        "services/run_processing.py",
        "services/sandbox_runs.py",
        "jobs/webhooks.py",
        "jobs/quota_notice.py",
        "jobs/reviews.py",
        "jobs/sandbox.py",
        "cli/deliveries.py",
        "api/routes/webhooks.py",
        "api/body.py",
    ):
        tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            is_log_call = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "log"
            )
            if is_log_call:
                assert isinstance(node, ast.Call)
                keywords = {f"{keyword.arg}=" for keyword in node.keywords}
                assert not keywords & set(forbidden), (relative, node.lineno)


def test_webhook_payloads_are_kept_in_postgresql_only() -> None:
    # Phase 1.2 kept payloads and delivery ids in Redis. Nothing may be left
    # of that: Redis holds job pointers and the token cache.
    assert not (SOURCE_DIR / "github" / "webhook_deliveries.py").exists()
    offenders = [
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "codesage:webhook" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
    # The job is given the delivery id and nothing else.
    queue = (SOURCE_DIR / "jobs" / "queue.py").read_text(encoding="utf-8")
    assert "WebhookEnvelope" not in queue
    assert "payload" not in queue


def test_jobs_decide_nothing_and_let_no_exception_out() -> None:
    # A job that raises makes the queue library log the exception text.
    source = (SOURCE_DIR / "jobs" / "webhooks.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    jobs = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)]

    assert {job.name for job in jobs} == {
        "process_github_webhook",
        # No job: what is queued after the delivery is committed.
        "_follow_up",
        "recover_webhook_deliveries",
    }
    for job in jobs:
        handlers = [
            node for node in ast.walk(job) if isinstance(node, ast.ExceptHandler)
        ]
        assert [ast.unparse(h.type) for h in handlers if h.type] == ["Exception"]
        assert not [node for node in ast.walk(job) if isinstance(node, ast.Raise)]
    # No SQL and no model in the jobs layer.
    assert not {"sqlalchemy", "redis"} & _top_level(
        _imports(SOURCE_DIR / "jobs" / "webhooks.py")
    )


def test_processing_code_never_logs_an_exception_message() -> None:
    # Only the class name of an error is ever logged or stored.
    for relative in (
        "services/webhooks.py",
        "services/webhook_processing.py",
        "services/pull_requests.py",
        "services/pull_reader.py",
        "services/quota_notice.py",
        "services/run_processing.py",
        "services/sandbox_runs.py",
        "jobs/webhooks.py",
        "jobs/quota_notice.py",
        "jobs/reviews.py",
        "jobs/sandbox.py",
    ):
        source = (SOURCE_DIR / relative).read_text(encoding="utf-8")
        assert "str(exc)" not in source, relative
        assert "repr(exc)" not in source, relative
        assert "exc_info" not in source, relative
        assert "log.exception" not in source, relative
