"""Date-only visit scheduling policy for automatic dispatch."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func


# JobCreate currently stores a date, not a time. Until a time is supplied,
# treat the appointment as 09:00 in the owning organization's configured
# timezone (settings.timezone); UTC is the documented fallback.
DEFAULT_VISIT_TIME = time(hour=9)
DEFAULT_TIMEZONE = "UTC"
CUSTOMER_BOOKING_TIMEZONE = "Asia/Kolkata"
DISPATCH_LEAD_TIME = timedelta(hours=1)
OVERNIGHT_BOOKING_CUTOFF = time(hour=20)
MORNING_DISPATCH_TIME = time(hour=8)


def overnight_dispatch_due_at(created_at: datetime | None, timezone_name: str | None) -> datetime | None:
    """Return next-morning 8 AM for jobs created from 8 PM onward."""
    if created_at is None:
        return None
    try:
        zone = ZoneInfo(timezone_name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)

    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    local_created_at = created_at.astimezone(zone)
    if local_created_at.time().replace(tzinfo=None) < OVERNIGHT_BOOKING_CUTOFF:
        return None

    next_morning = datetime.combine(
        local_created_at.date() + timedelta(days=1),
        MORNING_DISPATCH_TIME,
        tzinfo=zone,
    )
    return next_morning.astimezone(timezone.utc)
TECHNICIAN_SLOT_BUFFER = timedelta(hours=2)

INACTIVE_JOB_STATUSES = {
    "COMPLETED", "CLOSED", "CANCELLED", "CANCELED", "REJECTED",
    "REJECTED_BY_TECHNICIAN",
}


def _value(source: Any, key: str, fallback: str | None = None) -> Any:
    if isinstance(source, Mapping):
        result = source.get(key)
        return result if result is not None else (source.get(fallback) if fallback else None)
    result = getattr(source, key, None)
    return result if result is not None else (getattr(source, fallback, None) if fallback else None)


def appointment_start(source: Any) -> datetime | None:
    """Interpret service date/time values as local Chennai wall time.

    Older customer jobs were stored with a UTC label even though the form
    submitted Chennai-local times. Normalize those legacy labels so existing
    jobs still block the same displayed time.
    """
    raw_date = _value(source, "preferred_visit_date", "preferred_service_date")
    raw_time = _value(source, "preferred_visit_time", "preferred_service_time")
    if raw_date is None or raw_time is None:
        return None

    try:
        if isinstance(raw_date, datetime):
            service_date = raw_date.date()
        elif isinstance(raw_date, date):
            service_date = raw_date
        else:
            service_date = date.fromisoformat(str(raw_date)[:10])

        if isinstance(raw_time, time):
            service_time = raw_time
        else:
            service_time = None
            for fmt in ("%I:%M %p", "%H:%M:%S", "%H:%M"):
                try:
                    service_time = datetime.strptime(str(raw_time).strip(), fmt).time()
                    break
                except ValueError:
                    continue
            if service_time is None:
                return None

        timezone_name = str(
            _value(source, "preferred_service_timezone") or CUSTOMER_BOOKING_TIMEZONE
        )
        if timezone_name.upper() in {"UTC", "ETC/UTC", "GMT"}:
            timezone_name = CUSTOMER_BOOKING_TIMEZONE
        try:
            zone = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo(CUSTOMER_BOOKING_TIMEZONE)
        return datetime.combine(service_date, service_time).replace(tzinfo=zone)
    except (TypeError, ValueError):
        return None


def find_conflicting_appointment(
    db,
    technician_id: int,
    requested_job: Any,
    *,
    exclude_job_id: int | None = None,
) -> tuple[Any | None, datetime | None]:
    """Return an assigned job within two hours of the requested slot, if any."""
    from app.models import Job

    requested_start = appointment_start(requested_job)
    if requested_start is None:
        return None, None

    query = db.query(Job).filter(
        Job.assigned_technician_id == int(technician_id),
        func.upper(Job.status).notin_(list(INACTIVE_JOB_STATUSES)),
    )
    if exclude_job_id is not None:
        query = query.filter(Job.id != int(exclude_job_id))

    for existing_job in query.all():
        existing_start = appointment_start(existing_job)
        if existing_start is None:
            continue
        if abs((requested_start - existing_start).total_seconds()) <= TECHNICIAN_SLOT_BUFFER.total_seconds():
            return existing_job, existing_start
    return None, None


def dispatch_due_at(visit_date: date, timezone_name: str | None, visit_time: time | None = None) -> datetime:
    try:
        zone = ZoneInfo(timezone_name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    visit_at = datetime.combine(visit_date, visit_time or DEFAULT_VISIT_TIME, tzinfo=zone)
    return (visit_at - DISPATCH_LEAD_TIME).astimezone(timezone.utc)


def is_dispatch_due(visit_date: date, timezone_name: str | None, now: datetime, visit_time: time | None = None) -> bool:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc) >= dispatch_due_at(visit_date, timezone_name, visit_time)
