"""``/api/v1/admin``: for administrators only.

    GET /api/v1/admin/audit-log       what administrators did, newest first
                                      (?changes_only=true: only changed values)
    GET /api/v1/admin/repositories    every repository, across all accounts
    GET /api/v1/admin/settings        switches, model, effort, price in force
    GET /api/v1/admin/budget          today and this month against their limits
    GET /api/v1/admin/reservations    money that is set aside right now
    GET /api/v1/admin/accounts        quota, reviews and budget of each account
    GET /api/v1/admin/sandbox-approvals    where tests may run
    GET /api/v1/admin/users           who signed in

    PUT  .../switches/ai              {"on": true}
    PUT  .../switches/sandbox         {"on": true}
    PUT  .../switches/signups         {"on": true}
    POST .../emergency-stop           (no body)
    POST .../emergency-stop/lift      {"stopped_at": "<as shown>"}
    PUT  .../budget/day, .../budget/month            {"limit_usd": "0.20"}
    PUT  .../accounts/{account_id}/budget            {"limit_usd": "0.20"}
    PUT  .../accounts/{account_id}/quota             {"reviews_per_day": 1, ...}
    PUT  .../repositories/{repository_id}/sandbox-approval    {"approved": true}

Each of them answers with the new state. When a change is refused, and what is
recorded, is in ``app.services.admin_actions``. Money is text with all its decimal
places, never a JSON number: those are floats in a browser.

ONE dependency guards the whole router (``get_admin``, named once in
``APIRouter(dependencies=...)``): a route added to this file is behind the
check and in the audit log without doing anything for it. A test walks all
routes of the application and fails if an ``/admin`` route lacks it.

Everybody who is not an administrator gets 404 here, for every address
and every method, whether the address exists or not. That is what the
last route in this file is for.

Each route has a ``name``. It is what the audit log records as the action
(``admin.<what>.<verb>``), so it is part of the route's meaning and not a
label to rename at will.

A body is read by ``body_of`` and not by FastAPI. FastAPI would answer a broken body
with 422 before the check has run, and so tell anybody that the address exists.

No answer here contains a token, a session or a key.
"""

from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from app.api.deps import get_admin, get_admin_service, get_request_record
from app.api.rate_limits import STOP_ROUTE, limit_admin
from app.core.config import MAX_REVIEW_QUOTA, Settings
from app.core.money import limit_usd
from app.services.admin import (
    DEFAULT_PAGE_SIZE,
    AdminContext,
    AdminRepository,
    AdminService,
    AuditEntry,
)
from app.services.admin_actions import (
    AdminActions,
    BudgetPeriodKind,
    Switch,
    usd_text,
)
from app.services.admin_views import AccountView, AdminViews, Spending
from app.services.consents import RequestRecord
from app.services.paging import MAX_PAGE_SIZE

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    # In this order: what is over the limit is not written to the audit log.
    dependencies=[Depends(limit_admin), Depends(get_admin)],
)

MAX_ID = 2**63 - 1

Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
Cursor = Annotated[int | None, Query(ge=1, le=MAX_ID)]


class AuditLogItem(BaseModel):
    id: int
    occurred_at: datetime
    actor_user_id: int
    actor_github_user_id: int
    action: str
    method: str
    route: str
    target_type: str | None
    target_id: int | None
    request_id: str
    # Of a change that was made: "on"/"off", an amount, or reviews "day/month".
    old_value: str | None
    new_value: str | None


class AuditLogList(BaseModel):
    entries: list[AuditLogItem]
    # Send as ``before`` to get older entries. null = no more.
    next_before: int | None


class AdminRepositoryItem(BaseModel):
    id: int
    github_repository_id: int
    full_name: str
    private: bool
    reviews_enabled: bool
    sandbox_approved: bool
    removed: bool
    installation_id: int
    account_login: str
    installation_suspended: bool
    installation_uninstalled: bool


class AdminRepositoryList(BaseModel):
    repositories: list[AdminRepositoryItem]
    next_after: int | None


def _audit_item(entry: AuditEntry) -> AuditLogItem:
    return AuditLogItem(
        id=entry.id,
        occurred_at=entry.occurred_at,
        actor_user_id=entry.actor_user_id,
        actor_github_user_id=entry.actor_github_user_id,
        action=entry.action,
        method=entry.method,
        route=entry.route,
        target_type=entry.target_type,
        target_id=entry.target_id,
        request_id=entry.request_id,
        old_value=entry.old_value,
        new_value=entry.new_value,
    )


def _repository_item(repository: AdminRepository) -> AdminRepositoryItem:
    return AdminRepositoryItem(
        id=repository.repository_id,
        github_repository_id=repository.github_repository_id,
        full_name=repository.full_name,
        private=repository.private,
        reviews_enabled=repository.reviews_enabled,
        sandbox_approved=repository.sandbox_approved,
        removed=repository.removed,
        installation_id=repository.installation_id,
        account_login=repository.account_login,
        installation_suspended=repository.installation_suspended,
        installation_uninstalled=repository.installation_uninstalled,
    )


@router.get("/audit-log", response_model=AuditLogList, name="admin.audit_log.read")
async def read_audit_log(
    response: Response,
    admin: Annotated[AdminContext, Depends(get_admin)],
    service: Annotated[AdminService, Depends(get_admin_service)],
    limit: Limit = DEFAULT_PAGE_SIZE,
    before: Cursor = None,
    # Only what changed a value, without the requests.
    changes_only: bool = False,
) -> AuditLogList:
    response.headers["Cache-Control"] = "no-store"
    page = await service.audit_entries(
        admin, limit=limit, before_id=before, changes_only=changes_only
    )
    return AuditLogList(
        entries=[_audit_item(entry) for entry in page.entries],
        next_before=page.next_before,
    )


@router.get(
    "/repositories",
    response_model=AdminRepositoryList,
    name="admin.repositories.read",
)
async def read_repositories(
    response: Response,
    admin: Annotated[AdminContext, Depends(get_admin)],
    service: Annotated[AdminService, Depends(get_admin_service)],
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> AdminRepositoryList:
    response.headers["Cache-Control"] = "no-store"
    page = await service.repositories(admin, limit=limit, after_id=after)
    return AdminRepositoryList(
        repositories=[_repository_item(item) for item in page.repositories],
        next_after=page.next_after,
    )


# --- Money, accounts, switches: reading -----------------------------------------------


def get_admin_views(request: Request) -> AdminViews:
    return AdminViews(request.app.state.session_factory, request.app.state.settings)


Admin = Annotated[AdminContext, Depends(get_admin)]
Views = Annotated[AdminViews, Depends(get_admin_views)]


class EmergencyStopState(BaseModel):
    on: bool
    # Send it back to lift this stop and no newer one.
    stopped_at: datetime | None
    reason: str | None


class PriceState(BaseModel):
    """Dollars per million."""

    id: int
    effective_from: datetime
    input_usd: str
    cached_input_usd: str
    cache_write_usd: str
    output_usd: str
    covers_longest_call: bool


class AdminSettings(BaseModel):
    ai_enabled: bool
    emergency_stop: EmergencyStopState
    sandbox_enabled: bool
    # Whether somebody who has never signed in gets in.
    signups_enabled: bool
    # From the environment. Nothing here changes it.
    openai_live: bool
    model: str
    reasoning_effort_review: str
    reasoning_effort_tests: str
    # null = no price in force, so no call is possible.
    price: PriceState | None


class SpendingState(BaseModel):
    starts_on: date
    limit_usd: str
    spent_usd: str
    reserved_usd: str
    left_usd: str


class DefaultLimitsState(BaseModel):
    day_usd: str
    month_usd: str
    account_month_usd: str


class AdminBudget(BaseModel):
    day: SpendingState
    month: SpendingState
    # What the next day or month starts with (from the settings).
    defaults: DefaultLimitsState


class ReservationItem(BaseModel):
    id: int
    review_run_id: int | None
    # "reserved" (not sent) or "dispatched" (sent, the cost is not known yet).
    status: str
    reserved_usd: str
    created_at: datetime
    expires_at: datetime


class ReservationList(BaseModel):
    reservations: list[ReservationItem]
    next_after: int | None


class QuotaState(BaseModel):
    reviews_per_day: int
    reviews_per_month: int
    # true = nothing was set for this account.
    is_default: bool


class AccountItem(BaseModel):
    github_account_id: int
    account_login: str
    quota: QuotaState
    reviews_today: int
    reviews_this_month: int
    budget_month: SpendingState


class AccountList(BaseModel):
    accounts: list[AccountItem]
    next_after: int | None


class SandboxApprovalItem(BaseModel):
    id: int
    full_name: str
    private: bool
    account_login: str


class SandboxApprovalList(BaseModel):
    repositories: list[SandboxApprovalItem]
    next_after: int | None


class UserItem(BaseModel):
    id: int
    login: str
    created_at: datetime
    last_sign_in_at: datetime


class UserList(BaseModel):
    users: list[UserItem]
    next_after: int | None


def _spending(of: Spending) -> SpendingState:
    left = of.limit_usd - of.spent_usd - of.reserved_usd
    return SpendingState(
        starts_on=of.starts_on,
        limit_usd=usd_text(of.limit_usd),
        spent_usd=usd_text(of.spent_usd),
        reserved_usd=usd_text(of.reserved_usd),
        # Below zero after a limit was lowered, or a call cost more than reserved.
        left_usd=usd_text(max(left, Decimal(0))),
    )


def _account(of: AccountView) -> AccountItem:
    return AccountItem(
        github_account_id=of.github_account_id,
        account_login=of.account_login,
        quota=QuotaState(
            reviews_per_day=of.reviews_per_day,
            reviews_per_month=of.reviews_per_month,
            is_default=of.quota_is_default,
        ),
        reviews_today=of.reviews_today,
        reviews_this_month=of.reviews_this_month,
        budget_month=_spending(of.budget),
    )


async def _settings_now(admin: AdminContext, views: AdminViews) -> AdminSettings:
    found = await views.settings(admin)
    switches, price = found.switches, found.price
    return AdminSettings(
        ai_enabled=switches.ai_enabled,
        emergency_stop=EmergencyStopState(
            on=switches.stopped_at is not None,
            stopped_at=switches.stopped_at,
            reason=switches.stop_reason,
        ),
        sandbox_enabled=switches.sandbox_enabled,
        signups_enabled=switches.signups_enabled,
        openai_live=found.openai_live,
        model=found.model,
        reasoning_effort_review=found.effort_review,
        reasoning_effort_tests=found.effort_tests,
        price=None
        if price is None
        else PriceState(
            id=price.id,
            effective_from=price.effective_from,
            input_usd=str(price.input_usd),
            cached_input_usd=str(price.cached_input_usd),
            cache_write_usd=str(price.cache_write_usd),
            output_usd=str(price.output_usd),
            covers_longest_call=price.covers_longest_call,
        ),
    )


async def _budget_now(admin: AdminContext, views: AdminViews) -> AdminBudget:
    found = await views.budget(admin)
    return AdminBudget(
        day=_spending(found.day),
        month=_spending(found.month),
        defaults=DefaultLimitsState(
            day_usd=usd_text(found.defaults.global_day),
            month_usd=usd_text(found.defaults.global_month),
            account_month_usd=usd_text(found.defaults.account_month),
        ),
    )


@router.get("/settings", response_model=AdminSettings, name="admin.settings.read")
async def read_settings(
    response: Response, admin: Admin, views: Views
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    return await _settings_now(admin, views)


@router.get("/budget", response_model=AdminBudget, name="admin.budget.read")
async def read_budget(response: Response, admin: Admin, views: Views) -> AdminBudget:
    response.headers["Cache-Control"] = "no-store"
    return await _budget_now(admin, views)


@router.get(
    "/reservations", response_model=ReservationList, name="admin.reservations.read"
)
async def read_reservations(
    response: Response,
    admin: Admin,
    views: Views,
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> ReservationList:
    response.headers["Cache-Control"] = "no-store"
    page = await views.reservations(admin, limit=limit, after_id=after)
    return ReservationList(
        reservations=[
            ReservationItem(
                id=one.id,
                review_run_id=one.review_run_id,
                status=one.status,
                reserved_usd=usd_text(one.reserved_usd),
                created_at=one.created_at,
                expires_at=one.expires_at,
            )
            for one in page.reservations
        ],
        next_after=page.next_after,
    )


@router.get("/accounts", response_model=AccountList, name="admin.accounts.read")
async def read_accounts(
    response: Response,
    admin: Admin,
    views: Views,
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> AccountList:
    response.headers["Cache-Control"] = "no-store"
    page = await views.accounts(admin, limit=limit, after_id=after)
    return AccountList(
        accounts=[_account(one) for one in page.accounts], next_after=page.next_after
    )


@router.get(
    "/sandbox-approvals",
    response_model=SandboxApprovalList,
    name="admin.sandbox_approvals.read",
)
async def read_sandbox_approvals(
    response: Response,
    admin: Admin,
    views: Views,
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> SandboxApprovalList:
    response.headers["Cache-Control"] = "no-store"
    page = await views.approvals(admin, limit=limit, after_id=after)
    return SandboxApprovalList(
        repositories=[
            SandboxApprovalItem(
                id=one.repository_id,
                full_name=one.full_name,
                private=one.private,
                account_login=one.account_login,
            )
            for one in page.repositories
        ],
        next_after=page.next_after,
    )


@router.get("/users", response_model=UserList, name="admin.users.read")
async def read_users(
    response: Response,
    admin: Admin,
    views: Views,
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> UserList:
    response.headers["Cache-Control"] = "no-store"
    page = await views.users(admin, limit=limit, after_id=after)
    return UserList(
        users=[
            UserItem(
                id=one.id,
                login=one.login,
                created_at=one.created_at,
                last_sign_in_at=one.last_sign_in_at,
            )
            for one in page.users
        ],
        next_after=page.next_after,
    )


# --- Changes --------------------------------------------------------------------------


def get_admin_actions(request: Request) -> AdminActions:
    state = request.app.state
    settings: Settings = state.settings
    return AdminActions(
        state.session_factory,
        settings,
        text_version=state.consent_service.current_version,
    )


Actions = Annotated[AdminActions, Depends(get_admin_actions)]
Record = Annotated[RequestRecord, Depends(get_request_record)]
RowId = Annotated[int, Path(ge=1, le=MAX_ID)]

_Body = TypeVar("_Body", bound=BaseModel)


def body_of(model: type[_Body]) -> Callable[..., Awaitable[_Body]]:
    """The body as ``model``, read AFTER the check (see above)."""

    async def read(request: Request, _admin: Admin) -> _Body:
        try:
            return model.model_validate_json(await request.body())
        except ValidationError as exc:
            problems = exc.errors(
                include_input=False, include_url=False, include_context=False
            )
        raise RequestValidationError(
            [{**one, "loc": ("body", *one["loc"])} for one in problems]
        )

    return read


class _Strict(BaseModel):
    """Closed and strict, like the consent bodies."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SwitchRequest(_Strict):
    on: StrictBool


class LiftRequest(_Strict):
    stopped_at: AwareDatetime


class ApprovalRequest(_Strict):
    approved: StrictBool


def _usable_limit(text: str) -> str:
    # Refuses zero and more than the highest amount (``InvalidAmountError``).
    limit_usd(Decimal(text))
    return text


class LimitRequest(_Strict):
    # Text, not a number, and not more places than are stored: nothing is rounded.
    limit_usd: Annotated[
        str,
        Field(pattern=r"^[0-9]{1,7}(\.[0-9]{1,8})?$"),
        AfterValidator(_usable_limit),
    ]


Reviews = Annotated[int, Field(ge=0, le=MAX_REVIEW_QUOTA)]


class QuotaRequest(_Strict):
    # Zero means: no reviews.
    reviews_per_day: Reviews
    reviews_per_month: Reviews

    @model_validator(mode="after")
    def _a_day_is_within_its_month(self) -> "QuotaRequest":
        if self.reviews_per_day > self.reviews_per_month:
            raise ValueError("a day cannot have more reviews than its month")
        return self


class ApprovalState(BaseModel):
    repository_id: int
    sandbox_approved: bool


@router.put("/switches/ai", response_model=AdminSettings, name="admin.ai_switch.set")
async def set_ai(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[SwitchRequest, Depends(body_of(SwitchRequest))],
    actions: Actions,
    views: Views,
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    await actions.set_switch(admin, record, Switch.AI, on=body.on)
    return await _settings_now(admin, views)


@router.put(
    "/switches/sandbox", response_model=AdminSettings, name="admin.sandbox_switch.set"
)
async def set_sandbox(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[SwitchRequest, Depends(body_of(SwitchRequest))],
    actions: Actions,
    views: Views,
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    await actions.set_switch(admin, record, Switch.SANDBOX, on=body.on)
    return await _settings_now(admin, views)


@router.put(
    "/switches/signups", response_model=AdminSettings, name="admin.signups_switch.set"
)
async def set_signups(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[SwitchRequest, Depends(body_of(SwitchRequest))],
    actions: Actions,
    views: Views,
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    await actions.set_switch(admin, record, Switch.SIGNUPS, on=body.on)
    return await _settings_now(admin, views)


@router.post("/emergency-stop", response_model=AdminSettings, name=STOP_ROUTE)
async def stop_everything(
    response: Response, admin: Admin, record: Record, actions: Actions, views: Views
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    await actions.stop(admin, record)
    return await _settings_now(admin, views)


@router.post(
    "/emergency-stop/lift",
    response_model=AdminSettings,
    name="admin.emergency_stop.lift",
)
async def lift_the_stop(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[LiftRequest, Depends(body_of(LiftRequest))],
    actions: Actions,
    views: Views,
) -> AdminSettings:
    response.headers["Cache-Control"] = "no-store"
    await actions.lift_stop(admin, record, shown=body.stopped_at)
    return await _settings_now(admin, views)


@router.put("/budget/day", response_model=AdminBudget, name="admin.day_limit.set")
async def lower_day(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[LimitRequest, Depends(body_of(LimitRequest))],
    actions: Actions,
    views: Views,
) -> AdminBudget:
    response.headers["Cache-Control"] = "no-store"
    limit = Decimal(body.limit_usd)
    await actions.lower_global_limit(admin, record, BudgetPeriodKind.DAY, limit)
    return await _budget_now(admin, views)


@router.put("/budget/month", response_model=AdminBudget, name="admin.month_limit.set")
async def lower_month(
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[LimitRequest, Depends(body_of(LimitRequest))],
    actions: Actions,
    views: Views,
) -> AdminBudget:
    response.headers["Cache-Control"] = "no-store"
    limit = Decimal(body.limit_usd)
    await actions.lower_global_limit(admin, record, BudgetPeriodKind.MONTH, limit)
    return await _budget_now(admin, views)


@router.put(
    "/accounts/{account_id}/budget",
    response_model=AccountItem,
    name="admin.account_limit.set",
)
async def lower_account(
    account_id: RowId,
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[LimitRequest, Depends(body_of(LimitRequest))],
    actions: Actions,
    views: Views,
) -> AccountItem:
    response.headers["Cache-Control"] = "no-store"
    limit = Decimal(body.limit_usd)
    await actions.lower_account_limit(admin, record, account_id, limit)
    return _account(await views.account(admin, account_id))


@router.put(
    "/accounts/{account_id}/quota", response_model=AccountItem, name="admin.quota.set"
)
async def set_quota(
    account_id: RowId,
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[QuotaRequest, Depends(body_of(QuotaRequest))],
    actions: Actions,
    views: Views,
) -> AccountItem:
    response.headers["Cache-Control"] = "no-store"
    await actions.set_quota(
        admin,
        record,
        account_id,
        per_day=body.reviews_per_day,
        per_month=body.reviews_per_month,
    )
    return _account(await views.account(admin, account_id))


@router.put(
    "/repositories/{repository_id}/sandbox-approval",
    response_model=ApprovalState,
    name="admin.sandbox_approval.set",
)
async def set_sandbox_approval(
    repository_id: RowId,
    response: Response,
    admin: Admin,
    record: Record,
    body: Annotated[ApprovalRequest, Depends(body_of(ApprovalRequest))],
    actions: Actions,
) -> ApprovalState:
    response.headers["Cache-Control"] = "no-store"
    await actions.set_approval(admin, record, repository_id, approved=body.approved)
    return ApprovalState(repository_id=repository_id, sandbox_approved=body.approved)


# LAST on purpose: it matches every address and method under /admin that
# no route above took. Without it a wrong method on a real address would be
# answered with 405 by the framework, before any check, and so tell anybody
# that the address exists. With it such a request reaches the router's
# dependency like every other one: 404 for everybody who is not an admin.
# A method that is not in this list is made a 404 in ``app.api.error_handlers``.
@router.api_route(
    "/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
    name="admin.unknown_address.request",
)
async def unknown_address() -> None:
    raise HTTPException(status_code=404)
