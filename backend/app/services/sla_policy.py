"""Resolution SLA policy lookup and deadline creation.

The built-in priority targets are demo defaults taken from the FieldOps SLA
procedure. Providers can override them in Organization.settings.sla_policy.
All targets are minutes from booking time; this initial implementation uses
elapsed time and does not apply business calendars.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import Job, Organization


DEMO_RESOLUTION_MINUTES_BY_PRIORITY = {
    "P1": 120,
    "CRITICAL": 120,
    "P2": 240,
    "HIGH": 240,
    "P3": 480,
    "MEDIUM": 480,
    "P4": 1440,
    "P5": 1440,
    "LOW": 1440,
}


def _normalize_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def get_resolution_sla_minutes(
    db: Session,
    tenant_id: str | None,
    service_type: str | None,
    priority: str | None,
) -> int:
    """Resolve provider override first, then the documented demo defaults."""
    normalized_priority = (priority or "MEDIUM").strip().upper()
    settings: dict[str, Any] = {}
    if tenant_id:
        organization = db.query(Organization).filter(Organization.id == tenant_id).first()
        if organization and isinstance(organization.settings, dict):
            settings = organization.settings

    policy = settings.get("sla_policy") if isinstance(settings, dict) else None
    if isinstance(policy, dict) and policy.get("enabled", True):
        by_service = policy.get("resolution_minutes_by_service", {})
        if isinstance(by_service, dict) and service_type:
            service_policy = by_service.get(service_type.strip().upper())
            if isinstance(service_policy, dict):
                value = service_policy.get(normalized_priority)
                if isinstance(value, int) and value > 0:
                    return value
        by_priority = policy.get("resolution_minutes_by_priority", {})
        if isinstance(by_priority, dict):
            value = by_priority.get(normalized_priority)
            if isinstance(value, int) and value > 0:
                return value

    return DEMO_RESOLUTION_MINUTES_BY_PRIORITY.get(
        normalized_priority,
        DEMO_RESOLUTION_MINUTES_BY_PRIORITY["MEDIUM"],
    )


def ensure_job_sla_deadline(db: Session, job: Job) -> datetime:
    """Preserve a saved deadline or set one from the booking time and policy."""
    if job.sla_deadline is not None:
        return _normalize_datetime(job.sla_deadline)

    booked_at = _normalize_datetime(job.created_at)
    minutes = get_resolution_sla_minutes(
        db,
        job.tenant_id,
        job.service_type,
        job.priority,
    )
    job.sla_deadline = booked_at + timedelta(minutes=minutes)
    return job.sla_deadline
