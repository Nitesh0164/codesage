"""SQLAlchemy ORM models: the database tables as Python classes.

The bottom layer. Models import nothing from api, services or repositories.

Every model is imported here, so that ``Base.metadata`` knows all tables as
soon as ``app.models`` is imported (the migrations rely on that).
"""

from app.models.account_quota import AccountQuota
from app.models.app_settings import AppSettings
from app.models.audit_log import AuditLog
from app.models.base import Base
from app.models.budget_period import BudgetPeriod, BudgetPeriodKind, BudgetScope
from app.models.budget_reservation import BudgetReservation, ReservationStatus
from app.models.consent_text_activation import ConsentTextActivation
from app.models.finding import StoredFinding
from app.models.generated_test import GeneratedTestStatus, NoTestReason, StoredTest
from app.models.installation import Installation
from app.models.model_price import ModelPrice
from app.models.pull_request import PullRequest
from app.models.repo_access import PERMISSION_LEVELS, RepoAccess
from app.models.repo_consent import REVOKE_REASONS, RepoConsent
from app.models.repository import Repository
from app.models.review_run import ReviewRun, ReviewRunStatus, RunEnd
from app.models.sandbox_execution import (
    SandboxExecution,
    SandboxLimit,
    SandboxOutcome,
    SandboxReason,
)
from app.models.tool_call import ToolCallRecord, ToolName, ToolOutcome
from app.models.usage_ledger import LlmOutcome, LlmProvider, LlmTask, UsageEntry
from app.models.user import User
from app.models.user_credential import UserCredential
from app.models.user_session import UserSession
from app.models.webhook_delivery import DeliveryStatus, WebhookDelivery

__all__ = [
    "AccountQuota",
    "AppSettings",
    "AuditLog",
    "Base",
    "BudgetPeriod",
    "BudgetPeriodKind",
    "BudgetReservation",
    "BudgetScope",
    "ConsentTextActivation",
    "DeliveryStatus",
    "GeneratedTestStatus",
    "PERMISSION_LEVELS",
    "Installation",
    "LlmOutcome",
    "LlmProvider",
    "LlmTask",
    "ModelPrice",
    "NoTestReason",
    "PullRequest",
    "REVOKE_REASONS",
    "RepoAccess",
    "RepoConsent",
    "Repository",
    "ReservationStatus",
    "ReviewRun",
    "ReviewRunStatus",
    "RunEnd",
    "SandboxExecution",
    "SandboxLimit",
    "SandboxOutcome",
    "SandboxReason",
    "StoredFinding",
    "StoredTest",
    "ToolCallRecord",
    "ToolName",
    "ToolOutcome",
    "UsageEntry",
    "User",
    "UserCredential",
    "UserSession",
    "WebhookDelivery",
]
