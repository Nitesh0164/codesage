"""``/api/v1/repos/{repo_id}/runs``: what became of the pull requests.

    GET .../runs                        a page of them, newest first
    GET .../runs/{run_id}               one of them
    GET .../runs/{run_id}/findings      what the review found
    GET .../runs/{run_id}/tool-calls    what the model looked at
    GET .../runs/{run_id}/usage         its calls: tokens and cost
    GET .../runs/{run_id}/tests         tests the model wrote, and how they ran

For everybody who may read the repository at GitHub. Anything else is 404: a
repository the user may not see, a run of another repository, and a run from the time
of a former owner.

**The code in a finding goes after 30 days.** Then ``code_purged_at`` says when, and
``title``, ``message``, ``suggestion`` and ``snippet`` are null. The same goes for the
code of a test and for what pytest said about it (``purged_at``).

**Money is a text** (``"0.0012300000"``): a JSON number becomes a float in the
browser, and that is no exact amount.

The models below are the whole answer: a column that is not named here is not sent.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, PlainSerializer

from app.api.deps import get_current_user, get_run_view_service
from app.api.rate_limits import limit_user
from app.api.routes.repos import MAX_ID, RepoId
from app.services.paging import MAX_PAGE_SIZE
from app.services.run_views import DEFAULT_PAGE_SIZE, RunViewService
from app.services.sessions import SignedInUser


def _never_stored(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/repos/{repo_id}/runs",
    tags=["runs"],
    dependencies=[Depends(limit_user), Depends(_never_stored)],
)

User = Annotated[SignedInUser, Depends(get_current_user)]
Service = Annotated[RunViewService, Depends(get_run_view_service)]
RunId = Annotated[int, Path(ge=1, le=MAX_ID)]
# Not ``str``: that writes small amounts as "1E-7".
Usd = Annotated[Decimal, PlainSerializer(lambda usd: format(usd, "f"), str)]


class _Item(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class RunItem(_Item):
    id: int
    pull_request_number: int
    status: str
    # Why there is no review. null = there is one, or the status says it all.
    end_reason: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # The commits that were compared. null = it did not get that far.
    head_sha: str | None
    base_sha: str | None
    # Both or none.
    files_reviewed: int | None
    files_left_out: int | None


class RunList(_Item):
    runs: list[RunItem]
    # Send as ``before`` to get older runs. null = no more.
    next_before: int | None


class FindingItem(_Item):
    id: int
    path: str
    line: int
    end_line: int
    severity: str
    category: str
    source: str
    confidence: float
    rule: str | None
    title: str | None
    message: str | None
    suggestion: str | None
    snippet: str | None
    code_purged_at: datetime | None


class FindingList(BaseModel):
    findings: list[FindingItem]


class ToolCallItem(_Item):
    id: int
    step: int
    tool: str
    outcome: str
    path: str | None
    line_start: int | None
    line_end: int | None
    duration_ms: int
    created_at: datetime


class ToolCallList(BaseModel):
    tool_calls: list[ToolCallItem]


class CallItem(_Item):
    at: datetime
    # true = no model was asked and nothing was spent.
    simulated: bool
    # null = still under way, or it was never written down how it went.
    outcome: str | None
    task: str | None
    model: str | None
    reasoning_effort: str | None
    duration_ms: int | None
    # null = not known. Cached input is a part of the input.
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    # null = under way.
    cost_usd: Usd | None
    # false = nobody knows the real cost, so the most it can be was charged.
    cost_is_exact: bool


class Usage(_Item):
    calls: list[CallItem]
    total_usd: Usd
    # false = a call is still under way.
    total_is_final: bool


class TestAttempt(_Item):
    # 2 = after the one repair.
    attempt: int
    outcome: str
    # null = it has not ended, or nobody knows how.
    reason: str | None
    # "time" or "memory", if a limit ended it.
    limit_hit: str | None
    duration_ms: int | None
    # Fetching the packages, once for all tests: on every attempt 1.
    install_ms: int | None
    created_at: datetime
    finished_at: datetime | None
    # What pytest said about what failed.
    output: str | None
    # The repaired test. null for attempt 1: its code is that of the test.
    code: str | None
    purged_at: datetime | None


class TestItem(_Item):
    id: int
    # The function it is for.
    path: str
    name: str
    line: int
    status: str
    # Why there is no test. null = there is one.
    reason: str | None
    code: str | None
    code_purged_at: datetime | None
    # Empty = it was not run.
    attempts: list[TestAttempt]


class TestList(BaseModel):
    tests: list[TestItem]
    # Whether tests are written at the moment. Nothing stored says how it was when the
    # run was reviewed.
    writing_enabled: bool


@router.get("", response_model=RunList)
async def list_runs(
    repo_id: RepoId,
    user: User,
    service: Service,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    before: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
) -> RunList:
    page = await service.runs(user, repo_id, limit=limit, before_id=before)
    return RunList.model_validate(page)


@router.get("/{run_id}", response_model=RunItem)
async def get_run(
    repo_id: RepoId, run_id: RunId, user: User, service: Service
) -> RunItem:
    return RunItem.model_validate(await service.run(user, repo_id, run_id))


@router.get("/{run_id}/findings", response_model=FindingList)
async def list_findings(
    repo_id: RepoId, run_id: RunId, user: User, service: Service
) -> FindingList:
    found = await service.findings(user, repo_id, run_id)
    return FindingList(findings=[FindingItem.model_validate(one) for one in found])


@router.get("/{run_id}/tool-calls", response_model=ToolCallList)
async def list_tool_calls(
    repo_id: RepoId, run_id: RunId, user: User, service: Service
) -> ToolCallList:
    found = await service.tool_calls(user, repo_id, run_id)
    return ToolCallList(tool_calls=[ToolCallItem.model_validate(one) for one in found])


@router.get("/{run_id}/usage", response_model=Usage)
async def get_usage(
    repo_id: RepoId, run_id: RunId, user: User, service: Service
) -> Usage:
    return Usage.model_validate(await service.usage(user, repo_id, run_id))


@router.get("/{run_id}/tests", response_model=TestList)
async def list_tests(
    repo_id: RepoId, run_id: RunId, user: User, service: Service, request: Request
) -> TestList:
    found = await service.tests(user, repo_id, run_id)
    return TestList(
        tests=[
            TestItem(
                id=one.test.id,
                path=one.test.path,
                name=one.test.name,
                line=one.test.line,
                status=one.test.status,
                reason=one.test.reason,
                code=one.test.code,
                code_purged_at=one.test.code_purged_at,
                attempts=[TestAttempt.model_validate(run) for run in one.attempts],
            )
            for one in found
        ],
        writing_enabled=request.app.state.settings.review_generate_tests,
    )
