import json
import os
import sys

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import InAppNotification, NotificationChannelDelivery, NotificationDelivery  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_notification_delivery_by_id_endpoint,
    get_notification_delivery_tracking_config_endpoint,
    get_notification_delivery_tracking_status_endpoint,
    list_notification_deliveries_endpoint,
    post_track_notification_delivery_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.notification_services import NotificationDeliveryTracker  # noqa: E402


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    InAppNotification.__table__.create(bind=engine)
    NotificationChannelDelivery.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_delivery_tracking_contract_and_exports():
    expected = {
        "status": "TRACKED",
        "delivery_statuses": [
            "QUEUED",
            "SENT",
            "DELIVERED",
            "FAILED",
            "RETRYING",
        ],
    }

    assert notification_services.track_notification_delivery() == expected
    assert notification_services.add_notification_delivery_tracking() == expected
    assert notification_services.get_delivery_tracking_status() == expected
    assert notification_services.AddNotificationDeliveryTracking() == expected
    assert notification_services.Add_notification_delivery_tracking() == expected
    assert notification_services.get_notification_delivery_tracking_status() == expected

    assert tasks.add_notification_delivery_tracking_task() == expected
    assert tasks.AddNotificationDeliveryTrackingTask() == expected
    assert tasks.Add_notification_delivery_tracking_task() == expected

    assert NotificationDelivery is not None
    assert NotificationChannelDelivery is not None

    cfg = notification_services.get_delivery_tracking_config()
    assert cfg["status"] == "TRACKED"
    assert cfg["delivery_statuses"] == expected["delivery_statuses"]
    assert cfg["trackable_channels"] == ["email", "in_app", "push", "sms"]
    assert cfg["terminal_statuses"] == ["DELIVERED", "FAILED"]
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"
    assert cfg["pii_logging_redacted"] is True


def test_delivery_lifecycle_queued_sent_retrying_delivered_and_idempotency(
    sqlite_db, monkeypatch
):
    broadcast_calls = []
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: broadcast_calls.append(kwargs) or {"broadcast": True},
    )

    tracker = NotificationDeliveryTracker(sqlite_db)

    # 1. Queue initial notification delivery
    queued = tracker.queue_delivery(
        tenant_id="tenant-track-1",
        channel="sms",
        recipient_id="tech-10",
        recipient_role="technician",
        job_id="job-500",
        correlation_id="corr-life-1",
        title="Job Assigned",
    )
    assert queued["status"] == "QUEUED"
    assert queued["attempts"] == 0
    assert queued["tenant_id"] == "tenant-track-1"
    assert queued["job_id"] == "job-500"
    assert queued["recipient_id"] == "tech-10"
    assert queued["correlation_id"] == "corr-life-1"
    assert queued["duplicate"] is False
    delivery_id = queued["delivery_id"]

    # Duplicate queue for same stable identity returns duplicate=True without new row
    dup = tracker.queue_delivery(
        tenant_id="tenant-track-1",
        channel="sms",
        recipient_id="tech-10",
        recipient_role="technician",
        job_id="job-500",
        correlation_id="corr-life-1",
    )
    assert dup["duplicate"] is True
    assert dup["delivery_id"] == delivery_id
    assert sqlite_db.query(NotificationChannelDelivery).count() == 1

    # 2. Attempt / Sent transition with provider SID
    sent = tracker.record_attempt(
        delivery_id=delivery_id,
        tenant_id="tenant-track-1",
        provider_id="SM_112233",
        correlation_id="corr-life-1",
    )
    assert sent["status"] == "SENT"
    assert sent["attempts"] == 1
    assert sent["provider_id"] == "SM_112233"

    # 3. Retrying transition on temporary failure
    retrying = tracker.mark_retrying(
        delivery_id=delivery_id,
        tenant_id="tenant-track-1",
        error_message="Transient 503 for user@example.com with api_key=secret123",
        correlation_id="corr-life-1",
    )
    assert retrying["status"] == "RETRYING"
    assert retrying["attempts"] == 2
    assert "user@example.com" not in (retrying["error_message"] or "")
    assert "secret123" not in (retrying["error_message"] or "")

    # 4. Terminal Delivered transition clears error and locks terminal state
    delivered = tracker.mark_delivered(
        delivery_id=delivery_id,
        tenant_id="tenant-track-1",
        provider_id="SM_112233",
        correlation_id="corr-life-1",
    )
    assert delivered["status"] == "DELIVERED"
    assert delivered["provider_id"] == "SM_112233"
    assert delivered["error_message"] is None
    assert delivered["updated_at"] is not None
    assert [h["status"] for h in delivered["status_history"]] == [
        "QUEUED",
        "SENT",
        "RETRYING",
        "DELIVERED",
    ]

    # Terminal DELIVERED state cannot regress back to FAILED or QUEUED
    protected = tracker.mark_failed(
        delivery_id=delivery_id,
        tenant_id="tenant-track-1",
        error_message="Late webhook failure",
    )
    assert protected["duplicate"] is True
    assert protected["status"] == "DELIVERED"

    # Broadcast statuses received (including RETRIED for RETRYING)
    assert [c["status"] for c in broadcast_calls] == [
        "QUEUED",
        "SENT",
        "RETRIED",
        "DELIVERED",
    ]


def test_failed_lifecycle_error_redaction_and_invalid_inputs(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    tracker = NotificationDeliveryTracker(sqlite_db)
    queued = tracker.queue_delivery(
        tenant_id="tenant-fail",
        channel="email",
        recipient_id="cust-99",
        job_id="job-999",
        correlation_id="corr-fail-1",
    )

    failed = tracker.mark_failed(
        delivery_id=queued["delivery_id"],
        tenant_id="tenant-fail",
        error_message="SendGrid SG.super_secret_token rejected alice@example.com token=xyz999",
    )
    assert failed["status"] == "FAILED"
    assert "SG.super_secret_token" not in failed["error_message"]
    assert "alice@example.com" not in failed["error_message"]
    assert "xyz999" not in failed["error_message"]

    # Re-queueing a previously failed delivery reclaims the stable record safely
    requeued = tracker.queue_delivery(
        tenant_id="tenant-fail",
        channel="email",
        recipient_id="cust-99",
        job_id="job-999",
        correlation_id="corr-fail-2",
    )
    assert requeued["delivery_id"] == queued["delivery_id"]
    assert requeued["status"] == "QUEUED"
    assert requeued["error_message"] is None

    # Invalid inputs raise ValueError cleanly
    with pytest.raises(ValueError, match="tenant_id"):
        tracker.queue_delivery(tenant_id=" ", channel="sms", recipient_id="r1")

    with pytest.raises(ValueError, match="Unsupported notification channel"):
        tracker.queue_delivery(tenant_id="t1", channel="pigeon", recipient_id="r1")

    with pytest.raises(ValueError, match="Unsupported notification delivery status"):
        notification_services.normalize_delivery_status("unknown_state")


def test_tenant_isolation_and_delivery_tracking_routes(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    tracker = NotificationDeliveryTracker(sqlite_db)
    d_a = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="push",
        recipient_id="tech-a",
        job_id="job-a1",
        correlation_id="corr-a",
    )
    tracker.mark_delivered(
        delivery_id=d_a["delivery_id"],
        tenant_id="tenant-a",
        provider_id="fcm-msg-a1",
        correlation_id="corr-a",
    )
    tracker.queue_delivery(
        tenant_id="tenant-b",
        channel="sms",
        recipient_id="tech-b",
        job_id="job-b1",
        correlation_id="corr-b",
    )

    # Cross-tenant get/transition blocked
    assert tracker.get_delivery(delivery_id=d_a["delivery_id"], tenant_id="tenant-b") is None
    with pytest.raises(ValueError, match="Delivery record not found"):
        tracker.mark_failed(
            delivery_id=d_a["delivery_id"],
            tenant_id="tenant-b",
            error_message="Unauthorized cross-tenant update",
        )

    # Route endpoints
    assert get_notification_delivery_tracking_status_endpoint(authorization="Bearer tok") == {
        "status": "TRACKED",
        "delivery_statuses": ["QUEUED", "SENT", "DELIVERED", "FAILED", "RETRYING"],
    }
    cfg = get_notification_delivery_tracking_config_endpoint(authorization="Bearer tok")
    assert cfg["status"] == "TRACKED"
    assert cfg["source_of_truth"] == "POSTGRESQL"

    listed_a = list_notification_deliveries_endpoint(
        job_id="job-a1",
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert listed_a["status"] == "TRACKED"
    assert listed_a["count"] == 1
    assert listed_a["deliveries"][0]["provider_id"] == "fcm-msg-a1"
    assert listed_a["deliveries"][0]["status"] == "DELIVERED"

    # Cross-tenant GET by ID returns 404
    with pytest.raises(HTTPException) as exc_info:
        get_notification_delivery_by_id_endpoint(
            delivery_id=d_a["delivery_id"],
            x_tenant_id="tenant-b",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_info.value.status_code == 404

    fetched_a = get_notification_delivery_by_id_endpoint(
        delivery_id=d_a["delivery_id"],
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert fetched_a["delivery_id"] == d_a["delivery_id"]
    assert fetched_a["tenant_id"] == "tenant-a"

    tracked_post = post_track_notification_delivery_endpoint(
        payload={"job_id": "job-a1", "channel": "push", "status": "DELIVERED"},
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert tracked_post["status"] == "TRACKED"
    assert tracked_post["checks"]["tracked_count"] == 1
    assert tracked_post["checks"]["status_normalized"] == "DELIVERED"

    # Invalid status filter raises 422
    with pytest.raises(HTTPException) as bad_exc:
        list_notification_deliveries_endpoint(
            status="INVALID_STAGE",
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_exc.value.status_code == 422
