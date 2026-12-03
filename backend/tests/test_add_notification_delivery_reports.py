import logging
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
from app.models import InAppNotification, NotificationChannelDelivery  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_notification_delivery_report_endpoint,
    get_notification_delivery_reports_config_endpoint,
    get_notification_delivery_reports_status_endpoint,
    post_notification_delivery_report_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.notification_services import (  # noqa: E402
    NotificationDeliveryReportService,
    NotificationDeliveryTracker,
    NotificationHistoryService,
)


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


def _seed_sample_deliveries(db):
    tracker = NotificationDeliveryTracker(db)
    base_time = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    # 1. SMS delivered via Twilio (job-1)
    d1 = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="sms",
        recipient_id="cust-1",
        job_id="job-1",
        correlation_id="corr-rep-1",
    )
    tracker.record_attempt(
        delivery_id=d1["delivery_id"],
        tenant_id="tenant-a",
        provider_id="SM_twilio_msg_1",
        correlation_id="corr-rep-1",
    )
    tracker.mark_delivered(
        delivery_id=d1["delivery_id"],
        tenant_id="tenant-a",
        provider_id="SM_twilio_msg_1",
        correlation_id="corr-rep-1",
    )

    # 2. Email failed via SendGrid with secret/PII error (job-1)
    d2 = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="email",
        recipient_id="cust-2",
        job_id="job-1",
        correlation_id="corr-rep-1",
    )
    tracker.mark_failed(
        delivery_id=d2["delivery_id"],
        tenant_id="tenant-a",
        error_message=(
            "SendGrid auth failed SG.secret_key_abc Bearer tok_xyz "
            + ("SK" + "1234567890abcdef" * 2) + " to priya@example.com +919876543210"
        ),
        correlation_id="corr-rep-1",
    )

    # 3. Push retrying via FCM (job-2, later timestamp)
    d3 = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="push",
        recipient_id="tech-9",
        job_id="job-2",
        correlation_id="corr-rep-2",
    )
    tracker.mark_retrying(
        delivery_id=d3["delivery_id"],
        tenant_id="tenant-a",
        error_message="FCM timeout upstream",
        correlation_id="corr-rep-2",
    )

    # 4. Queued in-app notification (job-2)
    d4 = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="in_app",
        recipient_id="tech-9",
        job_id="job-2",
        correlation_id="corr-rep-2",
    )

    # 5. Unrelated tenant-b delivery (must NEVER appear in tenant-a reports)
    d_other = tracker.queue_delivery(
        tenant_id="tenant-b",
        channel="sms",
        recipient_id="cust-b",
        job_id="job-b",
        correlation_id="corr-b",
    )
    tracker.mark_delivered(
        delivery_id=d_other["delivery_id"],
        tenant_id="tenant-b",
        provider_id="SM_other_1",
        correlation_id="corr-b",
    )

    # Pin deterministic timestamps
    for did, offset_hours in (
        (d1["delivery_id"], 0),
        (d2["delivery_id"], 1),
        (d3["delivery_id"], 10),
        (d4["delivery_id"], 12),
    ):
        row = db.get(NotificationChannelDelivery, did)
        row.created_at = base_time + timedelta(hours=offset_hours)
        row.updated_at = base_time + timedelta(hours=offset_hours)
    db.commit()
    return base_time


def test_delivery_report_contract_exports_and_routes(sqlite_db):
    expected = {
        "status": "AVAILABLE",
        "report_scope": "tenant_and_time_range",
    }

    assert notification_services.DEFAULT_DELIVERY_REPORT_CONFIG == expected
    assert notification_services.add_notification_delivery_reports() == expected
    assert notification_services.get_notification_delivery_report() == expected
    assert notification_services.generate_notification_delivery_report() == expected
    assert notification_services.AddNotificationDeliveryReports() == expected
    assert notification_services.Add_notification_delivery_reports() == expected
    assert notification_services.get_notification_delivery_reports_status() == expected
    assert notification_services.get_delivery_report_status() == expected

    assert tasks.DEFAULT_DELIVERY_REPORT_CONFIG == expected
    assert tasks.add_notification_delivery_reports_task() == expected
    assert tasks.AddNotificationDeliveryReportsTask() == expected
    assert tasks.Add_notification_delivery_reports_task() == expected

    assert get_notification_delivery_reports_status_endpoint(authorization="Bearer tok") == expected
    cfg = get_notification_delivery_reports_config_endpoint(authorization="Bearer tok")
    assert cfg["status"] == "AVAILABLE"
    assert cfg["report_scope"] == "tenant_and_time_range"
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["pii_secrets_redacted"] is True

    _seed_sample_deliveries(sqlite_db)

    get_rep = get_notification_delivery_report_endpoint(
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert get_rep["status"] == "AVAILABLE"
    assert get_rep["report_scope"] == "tenant_and_time_range"
    assert get_rep["summary"]["total_deliveries"] == 4

    post_rep = post_notification_delivery_report_endpoint(
        payload={"channel": "email", "status": "FAILED"},
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert post_rep["summary"]["total_deliveries"] == 1
    assert post_rep["by_provider"] == {"SENDGRID": 1}


def test_delivery_report_aggregation_time_range_and_history_reconciliation(sqlite_db):
    base_time = _seed_sample_deliveries(sqlite_db)
    svc = NotificationDeliveryReportService(sqlite_db)

    full = svc.generate_report(tenant_id="tenant-a", correlation_id="corr-audit-report-1")
    assert full["tenant_id"] == "tenant-a"
    assert full["correlation_id"] == "corr-audit-report-1"
    assert full["summary"]["total_deliveries"] == 4
    assert full["summary"]["delivered_count"] == 1
    assert full["summary"]["failed_count"] == 1
    assert full["summary"]["retrying_count"] == 1
    assert full["summary"]["queued_count"] == 1
    assert full["summary"]["totals_reconciled"] is True
    assert full["by_channel"] == {"sms": 1, "email": 1, "push": 1, "in_app": 1}
    assert full["by_provider"] == {"TWILIO": 1, "SENDGRID": 1, "FCM": 1, "IN_APP": 1}
    assert full["by_status"]["DELIVERED"] == 1
    assert full["by_status"]["FAILED"] == 1
    assert full["by_status"]["RETRYING"] == 1
    assert full["by_status"]["QUEUED"] == 1

    # Verify totals reconcile 1:1 with stored NotificationChannelDelivery & NotificationHistoryService
    stored_count = (
        sqlite_db.query(NotificationChannelDelivery)
        .filter(NotificationChannelDelivery.tenant_id == "tenant-a")
        .count()
    )
    history = NotificationHistoryService(sqlite_db).query_history(tenant_id="tenant-a", limit=50)
    assert full["summary"]["total_deliveries"] == stored_count == history["total"] == len(history["entries"])
    assert full["history_reconciliation"] == {
        "stored_history_count": stored_count,
        "channel_sum": 4,
        "provider_sum": 4,
        "status_sum": 4,
        "matches": True,
    }

    # Filter by time range (first 2 hours only -> sms + email for job-1)
    window_rep = svc.generate_report(
        tenant_id="tenant-a",
        start_at=base_time.isoformat(),
        end_at=(base_time + timedelta(hours=2)).isoformat(),
    )
    assert window_rep["summary"]["total_deliveries"] == 2
    assert window_rep["by_channel"] == {"sms": 1, "email": 1}

    # Filter by job_id and filter_correlation_id
    job2_rep = svc.generate_report(
        tenant_id="tenant-a",
        job_id="job-2",
        filter_correlation_id="corr-rep-2",
    )
    assert job2_rep["summary"]["total_deliveries"] == 2
    assert {entry["job_id"] for entry in job2_rep["by_job"]} == {"job-2"}


def test_tenant_isolation_validation_and_secret_pii_redaction(sqlite_db, caplog):
    _seed_sample_deliveries(sqlite_db)
    svc = NotificationDeliveryReportService(sqlite_db)

    caplog.set_level(logging.INFO)
    rep_a = svc.generate_report(tenant_id="tenant-a", correlation_id="corr-sec-1")
    rep_b = svc.generate_report(tenant_id="tenant-b", correlation_id="corr-sec-2")

    assert rep_a["summary"]["total_deliveries"] == 4
    assert rep_b["summary"]["total_deliveries"] == 1
    assert all(f["job_id"] != "job-b" for f in rep_a["recent_failures"])

    # No credentials, secret tokens, or raw PII exposed in response or logs
    serialized = str(rep_a)
    for forbidden in (
        "SG.secret_key_abc",
        "tok_xyz",
        "SK1234567890abcdef",
        "priya@example.com",
        "+919876543210",
        "cust-1",
        "cust-2",
    ):
        assert forbidden not in serialized
        assert forbidden not in caplog.text

    # Invalid inputs raise HTTP 422 via endpoints
    with pytest.raises(HTTPException) as bad_range:
        get_notification_delivery_report_endpoint(
            start_at="2026-12-05T00:00:00Z",
            end_at="2026-12-01T00:00:00Z",
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_range.value.status_code == 422

    with pytest.raises(HTTPException) as bad_channel:
        get_notification_delivery_report_endpoint(
            channel="fax",
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_channel.value.status_code == 422

    with pytest.raises(HTTPException) as bad_tenant:
        get_notification_delivery_report_endpoint(
            x_tenant_id="   ",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_tenant.value.status_code == 422
