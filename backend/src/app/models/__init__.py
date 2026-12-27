"""SQLAlchemy ORM models: the database tables as Python classes.

The bottom layer. Models import nothing from api, services or repositories.

Every model is imported here, so that ``Base.metadata`` knows all tables as
soon as ``app.models`` is imported (the migrations rely on that).
"""

from app.models.audit_log import AuditLog
from app.models.base import Base
from app.models.installation import Installation
from app.models.repo_access import PERMISSION_LEVELS, RepoAccess
from app.models.repository import Repository
from app.models.user import User
from app.models.user_credential import UserCredential
from app.models.user_session import UserSession
from app.models.webhook_delivery import DeliveryStatus, WebhookDelivery

__all__ = [
    "AuditLog",
    "Base",
    "DeliveryStatus",
    "PERMISSION_LEVELS",
    "Installation",
    "RepoAccess",
    "Repository",
    "User",
    "UserCredential",
    "UserSession",
    "WebhookDelivery",
]
