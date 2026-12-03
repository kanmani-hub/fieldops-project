import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.auth.dependencies import AuthenticatedUser  # noqa: E402
from app.auth.rbac import UserRole  # noqa: E402
from app.models import AuditEvent, InAppNotification, NotificationChannelDelivery  # noqa: E402
from app.routes.in_app_notifications import (  # noqa: E402
    apply_notification_history_retention_endpoint,
    cleanup_notifications,
    get_notification_history_config_endpoint,
    get_notification_history_endpoint,
    get_notification_history_status_endpoint,
    post_store_notification_history_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.notification_services import NotificationHistoryService  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    InAppNotification.__table__.create(bind=engine)
    NotificationChannelDelivery.__table__.create(bind=engine)
    AuditEvent.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _user(user_id="disp-1", tenant_id="tenant-a", role=UserRole.DISPATCHER):
    return AuthenticatedUser(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        jti="jti-test",
    )


def test_notification_history_contract_and_exports(sqlite_db):
    expected = {
        "status": "STORED",
        "history": "notification_delivery_and_event_history",
    }

    assert notification_services.store_notification_history() == expected
    assert notification_services.get_notification_history_status() == expected
    assert notification_services.StoreNotificationHistory() == expected
    assert notification_services.Store_notification_history() == expected
    assert notification_services.record_notification_history() == expected
    assert notification_services.get_notification_history() == expected

    assert tasks.store_notification_history_task() == expected
    assert tasks.StoreNotificationHistoryTask() == expected
    assert tasks.Store_notification_history_task() == expected

    cfg = notification_services.get_notification_history_config()
    assert cfg["status"] == "STORED"
    assert cfg["history"] == "notification_delivery_and_event_history"
    assert cfg["retention_days"] == 30
    assert cfg["audit_retention_days"] == 730
    assert cfg["channels"] == ["email", "in_app", "push", "sms"]
    assert cfg["privacy_redacted"] is True
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"


def test_store_notification_history_privacy_and_audit_event(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    svc = NotificationHistoryService(sqlite_db)
    entry = svc.record_history(
        tenant_id="tenant-hist-1",
        recipient_id="cust-10",
        recipient_role="customer",
        channel="email",
        event_type="job_completed",
        status="DELIVERED",
        job_id="job-300",
        provider_id="sg-msg-300",
        correlation_id="corr-hist-1",
        summary="Invoice sent to alice.private@example.com via SG.secret_key_abc phone +919876543210",
        error_message=None,
    )

    assert entry["tenant_id"] == "tenant-hist-1"
    assert entry["recipient_id"] == "cust-10"
    assert entry["recipient_role"] == "customer"
    assert entry["channel"] == "email"
    assert entry["event_type"] == "job_completed"
    assert entry["status"] == "DELIVERED"
    assert entry["provider_id"] == "sg-msg-300"
    assert entry["job_id"] == "job-300"
    assert entry["correlation_id"] == "corr-hist-1"
    assert entry["created_at"] is not None
    assert entry["expires_at"] is not None

    # Sensitive PII & secrets redacted from persisted notification, summary, and AuditEvent
    serialized = json.dumps(entry)
    assert "alice.private@example.com" not in serialized
    assert "SG.secret_key_abc" not in serialized
    assert "+919876543210" not in serialized

    audit = sqlite_db.query(AuditEvent).filter(AuditEvent.tenant_id == "tenant-hist-1").first()
    assert audit is not None
    assert audit.event_type == "notification_email_delivered"
    assert audit.correlation_id == "corr-hist-1"
    assert "SG.secret_key_abc" not in json.dumps(audit.details)
    assert "alice.private@example.com" not in json.dumps(audit.details)

    # Idempotent update on same deterministic identity does not duplicate delivery rows
    again = svc.record_history(
        tenant_id="tenant-hist-1",
        recipient_id="cust-10",
        recipient_role="customer",
        channel="email",
        event_type="job_completed",
        status="DELIVERED",
        job_id="job-300",
        provider_id="sg-msg-300",
        correlation_id="corr-hist-1",
    )
    assert again["delivery_id"] == entry["delivery_id"]
    assert sqlite_db.query(NotificationChannelDelivery).count() == 1

    # Validation checks
    with pytest.raises(ValueError, match="tenant_id"):
        svc.record_history(
            tenant_id="  ",
            recipient_id="c1",
            channel="sms",
            event_type="job_assigned",
        )
    with pytest.raises(ValueError, match="Unsupported notification channel"):
        svc.record_history(
            tenant_id="tenant-hist-1",
            recipient_id="c1",
            channel="fax",
            event_type="job_assigned",
        )
    with pytest.raises(ValueError, match="retention_days"):
        svc.apply_retention_policy(tenant_id="tenant-hist-1", retention_days=0)


def test_tenant_isolation_rbac_and_history_routes(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    disp_a = _user("disp-a", "tenant-a", UserRole.DISPATCHER)
    disp_b = _user("disp-b", "tenant-b", UserRole.DISPATCHER)
    cust_a = _user("cust-a1", "tenant-a", UserRole.CUSTOMER)
    tech_a = _user("tech-a1", "tenant-a", UserRole.TECHNICIAN)

    assert _run_sync(get_notification_history_status_endpoint(current_user=disp_a)) == {
        "status": "STORED",
        "history": "notification_delivery_and_event_history",
    }
    assert (
        _run_sync(get_notification_history_config_endpoint(current_user=disp_a))[
            "retention_days"
        ]
        == 30
    )

    stored_a = _run_sync(
        post_store_notification_history_endpoint(
            payload={
                "recipient_id": "cust-a1",
                "recipient_role": "customer",
                "channel": "sms",
                "event_type": "job_en_route",
                "status": "SENT",
                "job_id": "job-a1",
                "provider_id": "SM_A1",
                "correlation_id": "corr-a1",
                "summary": "Technician en route",
            },
            current_user=disp_a,
            db=sqlite_db,
        )
    )
    assert stored_a["status"] == "STORED"
    assert stored_a["checks"]["recorded"] is True

    _run_sync(
        post_store_notification_history_endpoint(
            payload={
                "recipient_id": "cust-b1",
                "recipient_role": "customer",
                "channel": "push",
                "event_type": "job_assigned",
                "status": "DELIVERED",
                "job_id": "job-b1",
            },
            current_user=disp_b,
            db=sqlite_db,
        )
    )

    # Tenant B dispatcher sees only Tenant B
    hist_b = _run_sync(
        get_notification_history_endpoint(
            channel="all",
            event_type=None,
            status=None,
            job_id=None,
            recipient_id=None,
            tenant_id=None,
            include_expired=False,
            limit=50,
            offset=0,
            current_user=disp_b,
            db=sqlite_db,
        )
    )
    assert hist_b["total"] == 1
    assert hist_b["entries"][0]["tenant_id"] == "tenant-b"
    assert hist_b["entries"][0]["recipient_id"] == "cust-b1"

    # Cross-tenant query param explicitly blocked with 403
    with pytest.raises(HTTPException) as exc_tenant:
        _run_sync(
            get_notification_history_endpoint(
                channel="all",
                event_type=None,
                status=None,
                job_id=None,
                recipient_id=None,
                tenant_id="tenant-a",
                include_expired=False,
                limit=50,
                offset=0,
                current_user=disp_b,
                db=sqlite_db,
            )
        )
    assert exc_tenant.value.status_code == 403

    # Customer can read own history and cannot query another customer
    cust_own = _run_sync(
        get_notification_history_endpoint(
            channel="all",
            event_type=None,
            status=None,
            job_id=None,
            recipient_id=None,
            tenant_id=None,
            include_expired=False,
            limit=50,
            offset=0,
            current_user=cust_a,
            db=sqlite_db,
        )
    )
    assert cust_own["total"] == 1

    with pytest.raises(HTTPException) as exc_other_rec:
        _run_sync(
            get_notification_history_endpoint(
                channel="all",
                event_type=None,
                status=None,
                job_id=None,
                recipient_id="cust-other",
                tenant_id=None,
                include_expired=False,
                limit=50,
                offset=0,
                current_user=cust_a,
                db=sqlite_db,
            )
        )
    assert exc_other_rec.value.status_code == 403

    # Technician cannot call POST /notifications/history/store
    with pytest.raises(HTTPException) as exc_tech_post:
        _run_sync(
            post_store_notification_history_endpoint(
                payload={"recipient_id": "t1", "channel": "sms", "event_type": "x"},
                current_user=tech_a,
                db=sqlite_db,
            )
        )
    assert exc_tech_post.value.status_code == 403


def test_retention_policy_cleanup_is_tenant_scoped(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    svc = NotificationHistoryService(sqlite_db)
    old_a = svc.record_history(
        tenant_id="tenant-ret-a",
        recipient_id="cust-1",
        channel="sms",
        event_type="job_assigned",
        status="SENT",
        job_id="job-old",
    )
    recent_a = svc.record_history(
        tenant_id="tenant-ret-a",
        recipient_id="cust-2",
        channel="email",
        event_type="job_completed",
        status="DELIVERED",
        job_id="job-recent",
    )
    old_b = svc.record_history(
        tenant_id="tenant-ret-b",
        recipient_id="cust-3",
        channel="push",
        event_type="job_assigned",
        status="DELIVERED",
        job_id="job-b-old",
    )

    # Backdate old_a and old_b to 45 days ago
    past = datetime.now(timezone.utc) - timedelta(days=45)
    for nid in (old_a["notification_id"], old_b["notification_id"]):
        notif = sqlite_db.get(InAppNotification, nid)
        notif.created_at = past
        notif.expires_at = past
    sqlite_db.commit()

    # Applying retention for tenant-ret-a removes only old_a, keeping recent_a and tenant-ret-b intact
    admin_a = _user("admin-a", "tenant-ret-a", UserRole.DISPATCHER)
    res = _run_sync(
        apply_notification_history_retention_endpoint(
            retention_days=30,
            current_user=admin_a,
            db=sqlite_db,
        )
    )
    assert res["deleted_notifications"] == 1
    assert res["deleted_deliveries"] == 1
    assert sqlite_db.get(InAppNotification, recent_a["notification_id"]) is not None
    assert sqlite_db.get(InAppNotification, old_b["notification_id"]) is not None

    # cleanup_notifications respects tenant scope for non-super-admin
    admin_b = _user("admin-b", "tenant-ret-b", UserRole.DISPATCHER)
    _run_sync(cleanup_notifications(current_user=admin_b, db=sqlite_db))
    assert sqlite_db.get(InAppNotification, old_b["notification_id"]) is None
    assert sqlite_db.get(InAppNotification, recent_a["notification_id"]) is not None

    # Durable AuditEvent rows remain within 730-day audit retention
    assert sqlite_db.query(AuditEvent).count() == 3
