import logging
import os
import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from twilio.base.exceptions import TwilioRestException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import (  # noqa: E402
    AuditEvent,
    InAppNotification,
    Job,
    NotificationChannelDelivery,
    Technician,
)
from app.routes.notifications import (  # noqa: E402
    get_provider_failure_config_endpoint,
    get_provider_failure_status_endpoint,
    post_handle_provider_failure_endpoint,
)
from app.services import fcm, notification_services  # noqa: E402
from app.services.ai.integrations.communication_integration import (  # noqa: E402
    CommunicationIntegration,
    CommunicationIntegrationError,
    classify_communication_failure,
)
from app.services.notification_services import (  # noqa: E402
    JobStatusEvent,
    NotificationDeliveryTracker,
    NotificationRouter,
    ProviderFailureHandler,
    classify_provider_failure,
    correlation_id_ctx,
)
from app.services.sms.twilio_service import classify_twilio_error  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Job.__table__.create(bind=engine)
    Technician.__table__.create(bind=engine)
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


def _seed_job(db, *, tenant_id="tenant-a", status="ASSIGNED", tech_id=1) -> Job:
    job = Job(
        tenant_id=tenant_id,
        customer_name="Priya Nair",
        location="12 MG Road",
        issue_description="AC not cooling",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 10),
        status=status,
        assigned_technician_id=tech_id,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_provider_failure_contract_exports_and_routes(sqlite_db):
    expected = {
        "status": "HANDLED",
        "failure_path": "RETRY_OR_TERMINAL_FAILURE",
    }

    assert notification_services.handle_provider_failures() == expected
    assert notification_services.handle_provider_failure() == expected
    assert notification_services.HandleProviderFailures() == expected
    assert notification_services.Handle_provider_failures() == expected
    assert notification_services.handle_notification_provider_failure() == expected
    assert notification_services.get_provider_failure_status() == expected

    assert fcm.DEFAULT_PROVIDER_FAILURE_CONFIG == expected

    assert tasks.handle_provider_failures_task() == expected
    assert tasks.HandleProviderFailuresTask() == expected
    assert tasks.Handle_provider_failures_task() == expected

    status_resp = get_provider_failure_status_endpoint(authorization="Bearer tok")
    assert status_resp == expected

    config_resp = get_provider_failure_config_endpoint(authorization="Bearer tok")
    assert config_resp["status"] == "HANDLED"
    assert config_resp["failure_path"] == "RETRY_OR_TERMINAL_FAILURE"
    assert set(config_resp["categories"]) >= {
        "timeout",
        "authentication",
        "rate_limit",
        "permanent_recipient",
        "provider_server_error",
        "network_error",
        "validation_error",
    }
    assert set(config_resp["providers"]) >= {"FCM", "TWILIO", "SENDGRID", "AI_COMMUNICATION"}
    assert config_resp["job_state_preserved"] is True

    handled = post_handle_provider_failure_endpoint(
        payload={
            "provider": "SENDGRID",
            "channel": "email",
            "status_code": 429,
            "job_id": "job-route-1",
            "recipient_id": "cust-1",
            "correlation_id": "corr-route-1",
        },
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert handled["status"] == "HANDLED"
    assert handled["failure_path"] == "RETRY_OR_TERMINAL_FAILURE"
    assert handled["category"] == "rate_limit"
    assert handled["decision_path"] == "RETRY"
    assert handled["job_state_preserved"] is True


def test_classification_across_providers_and_ai_communication():
    timeout_cls = classify_provider_failure(exc=TimeoutError("upstream timed out"))
    assert timeout_cls["category"] == "timeout"
    assert timeout_cls["retryable"] is True
    assert timeout_cls["terminal"] is False

    rate_cls = classify_provider_failure(status_code=429)
    assert rate_cls["category"] == "rate_limit"
    assert rate_cls["retryable"] is True

    auth_cls = classify_provider_failure(status_code=401)
    assert auth_cls["category"] == "authentication"
    assert auth_cls["retryable"] is False
    assert auth_cls["terminal"] is True

    perm_cls = classify_provider_failure(error_code="UnregisteredError")
    assert perm_cls["category"] == "permanent_recipient"
    assert perm_cls["retryable"] is False
    assert perm_cls["terminal"] is True

    server_cls = classify_provider_failure(status_code=503)
    assert server_cls["category"] == "provider_server_error"
    assert server_cls["retryable"] is True

    net_cls = classify_provider_failure(exc=ConnectionError("socket reset"))
    assert net_cls["category"] == "network_error"
    assert net_cls["retryable"] is True

    val_cls = classify_provider_failure(exc=ValueError("bad payload"))
    assert val_cls["category"] == "validation_error"
    assert val_cls["terminal"] is True

    # FCM wrapper
    fcm_unreg = fcm.get_fcm_failure_classification(error_code="UnregisteredError")
    assert fcm_unreg["category"] == "permanent_recipient"
    fcm_handled = fcm.handle_fcm_provider_failure(
        tenant_id="tenant-a",
        job_id="job-fcm-1",
        recipient_id="tech-9",
        correlation_id="corr-fcm-1",
        error_code="UnregisteredError",
    )
    assert fcm_handled["provider"] == "FCM"
    assert fcm_handled["channel"] == "push"
    assert fcm_handled["decision_path"] == "TERMINAL_FAILURE"

    # Twilio classifier
    assert classify_twilio_error(TimeoutError("twilio timeout"))["category"] == "timeout"
    assert classify_twilio_error(ConnectionError("twilio conn"))["category"] == "network_error"
    assert (
        classify_twilio_error(TwilioRestException(status=401, uri="/Messages", msg="Auth"))[
            "category"
        ]
        == "authentication"
    )
    assert (
        classify_twilio_error(TwilioRestException(status=429, uri="/Messages", msg="Rate"))[
            "category"
        ]
        == "rate_limit"
    )
    assert (
        classify_twilio_error(TwilioRestException(status=400, uri="/Messages", msg="Invalid To"))[
            "category"
        ]
        == "permanent_recipient"
    )
    assert (
        classify_twilio_error(TwilioRestException(status=503, uri="/Messages", msg="Upstream"))[
            "category"
        ]
        == "provider_server_error"
    )

    # AI communication classifier
    assert classify_communication_failure(TimeoutError("llm timeout")) == "timeout"
    assert classify_communication_failure(ConnectionError("llm conn")) == "network_error"
    assert classify_communication_failure(SimpleNamespace(status_code=403)) == "authentication"
    assert classify_communication_failure(SimpleNamespace(status_code=429)) == "rate_limit"
    assert classify_communication_failure(ValueError("bad template")) == "validation_error"
    assert classify_communication_failure(SimpleNamespace(status_code=500)) == "provider_server_error"


def test_handler_lifecycle_fallback_escalation_and_audit(sqlite_db):
    tracker = NotificationDeliveryTracker(sqlite_db)
    queued = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="sms",
        recipient_id="cust-10",
        job_id="101",
        correlation_id="corr-life-1",
    )
    delivery_id = queued["delivery_id"]

    handler = ProviderFailureHandler(sqlite_db)

    # 1. Transient timeout with defaults: RETRY without unconfigured fallback/escalation
    retry_res = handler.handle(
        provider="TWILIO",
        channel="sms",
        tenant_id="tenant-a",
        job_id="101",
        recipient_id="cust-10",
        delivery_id=delivery_id,
        correlation_id="corr-life-1",
        exc=TimeoutError("Twilio timeout"),
        attempt=1,
        max_retries=3,
    )
    assert retry_res["status"] == "HANDLED"
    assert retry_res["failure_path"] == "RETRY_OR_TERMINAL_FAILURE"
    assert retry_res["decision_path"] == "RETRY"
    assert retry_res["lifecycle_status"] == "RETRYING"
    assert retry_res["backoff_seconds"] == 1.0
    assert retry_res["fallback_channel"] is None
    assert retry_res["escalation_triggered"] is False
    assert retry_res["recorded_delivery"] is True
    assert retry_res["recorded_audit"] is True

    delivery = sqlite_db.get(NotificationChannelDelivery, delivery_id)
    assert delivery.status == "retrying"

    # 2. Terminal recipient failure with allow_fallback=True -> FALLBACK
    fb_res = handler.handle(
        provider="TWILIO",
        channel="sms",
        tenant_id="tenant-a",
        job_id="101",
        recipient_id="cust-10",
        delivery_id=delivery_id,
        correlation_id="corr-life-1",
        status_code=400,
        allow_fallback=True,
    )
    assert fb_res["decision_path"] == "FALLBACK"
    assert fb_res["lifecycle_status"] == "FAILED"
    assert fb_res["fallback_channel"] == "in_app"
    assert fb_res["escalation_triggered"] is False

    sqlite_db.refresh(delivery)
    assert delivery.status == "failed"

    # 3. Authentication failure with escalate_on_auth=True -> ESCALATED_TERMINAL_FAILURE
    esc_res = handler.handle(
        provider="SENDGRID",
        channel="email",
        tenant_id="tenant-a",
        job_id="101",
        recipient_id="cust-10",
        correlation_id="corr-auth-1",
        status_code=401,
        escalate_on_auth=True,
    )
    assert esc_res["category"] == "authentication"
    assert esc_res["decision_path"] == "ESCALATED_TERMINAL_FAILURE"
    assert esc_res["escalation_triggered"] is True
    assert esc_res["fallback_channel"] is None

    audits = (
        sqlite_db.query(AuditEvent)
        .filter(
            AuditEvent.tenant_id == "tenant-a",
            AuditEvent.event_type == "notification_provider_failure",
        )
        .all()
    )
    assert len(audits) == 3
    assert {a.correlation_id for a in audits} == {"corr-life-1", "corr-auth-1"}
    assert all(a.job_id == "101" for a in audits)


def test_job_state_preserved_when_router_and_failure_handler_fail(sqlite_db, monkeypatch):
    job = _seed_job(sqlite_db, tenant_id="tenant-a", status="ASSIGNED", tech_id=42)
    sqlite_db.add(
        Technician(
            tech_id="42",
            tenant_id="tenant-a",
            technician_name="Arjun",
            technician_skill="HVAC",
            technician_location="Bangalore",
            fcm_token="fcm-tok-42",
        )
    )
    sqlite_db.commit()

    # 1. ProviderFailureHandler terminal failure does not alter authoritative Job
    handler = ProviderFailureHandler(sqlite_db)
    term_res = handler.handle(
        provider="FCM",
        channel="push",
        tenant_id="tenant-a",
        job_id=str(job.id),
        recipient_id="42",
        correlation_id="corr-job-preserve-1",
        error_code="UnregisteredError",
    )
    assert term_res["decision_path"] == "TERMINAL_FAILURE"
    assert term_res["job_state_preserved"] is True

    sqlite_db.expire_all()
    fresh_job = sqlite_db.query(Job).filter(Job.id == job.id).one()
    assert fresh_job.status == "ASSIGNED"
    assert fresh_job.assigned_technician_id == 42

    # 2. NotificationRouter._send_push exception does not propagate or corrupt Job state
    orig_close = sqlite_db.close
    monkeypatch.setattr(sqlite_db, "close", lambda: None)
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: sqlite_db)

    async def _boom_fcm(*args, **kwargs):
        raise TimeoutError("FCM upstream timeout")

    async def _fake_safe_comm(*args, **kwargs):
        return SimpleNamespace(
            decision=SimpleNamespace(
                output=SimpleNamespace(title="Job Assigned", body="AC repair at 12 MG Road")
            )
        )

    router = NotificationRouter(fcm_service=_boom_fcm)
    monkeypatch.setattr(router, "_generate_safe_communication", _fake_safe_comm)

    event = JobStatusEvent(
        job_id=str(job.id),
        tenant_id="tenant-a",
        from_status="OPEN",
        to_status="ASSIGNED",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="HVAC repair",
        job_location="12 MG Road",
        technician_id="42",
        technician_name="Arjun",
        customer_id="cust-1",
        customer_name="Priya Nair",
        customer_phone="+919876543210",
        customer_email="priya@example.com",
        eta=None,
        notification_channels=["push"],
    )
    token = correlation_id_ctx.set("corr-push-preserve-1")
    try:
        sent = _run_sync(
            router._send_push(
                event=event,
                recipient_type="technician",
                payload={"job_id": job.id},
                priority="high",
                notification_type="assigned",
            )
        )
        assert sent is False
    finally:
        correlation_id_ctx.reset(token)
        monkeypatch.setattr(sqlite_db, "close", orig_close)

    sqlite_db.expire_all()
    after_push_job = sqlite_db.query(Job).filter(Job.id == job.id).one()
    assert after_push_job.status == "ASSIGNED"
    assert after_push_job.assigned_technician_id == 42


def test_tenant_isolation_validation_and_secret_pii_redaction(sqlite_db, caplog):
    tracker = NotificationDeliveryTracker(sqlite_db)
    queued = tracker.queue_delivery(
        tenant_id="tenant-a",
        channel="email",
        recipient_id="cust-1",
        job_id="job-55",
        correlation_id="corr-iso-1",
    )
    delivery_id = queued["delivery_id"]

    # Cross-tenant delivery update must fail with 422 via route / ValueError via handler
    with pytest.raises(HTTPException) as exc_info:
        post_handle_provider_failure_endpoint(
            payload={
                "provider": "SENDGRID",
                "channel": "email",
                "delivery_id": delivery_id,
                "status_code": 500,
            },
            x_tenant_id="tenant-b",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_info.value.status_code == 422

    # Invalid channel raises 422
    with pytest.raises(HTTPException) as bad_ch:
        post_handle_provider_failure_endpoint(
            payload={"provider": "TWILIO", "channel": "carrier_pigeon", "status_code": 500},
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_ch.value.status_code == 422

    # Secrets and PII must be redacted from error_message, AuditEvent, and logs
    raw_secret_err = (
        "SendGrid failed with SG.top_secret_key_123 Bearer super_jwt_token "
        + ("SK" + "1234567890abcdef" * 2) + " for priya.nair@example.com +919876543210"
    )
    caplog.set_level(logging.WARNING)
    handler = ProviderFailureHandler(sqlite_db)
    res = handler.handle(
        provider="SENDGRID",
        channel="email",
        tenant_id="tenant-a",
        job_id="job-redact-1",
        recipient_id="cust-99",
        correlation_id="corr-redact-1",
        status_code=502,
        error_message=raw_secret_err,
    )

    for forbidden in (
        "SG.top_secret_key_123",
        "super_jwt_token",
        "SK1234567890abcdef",
        "priya.nair@example.com",
        "+919876543210",
    ):
        assert forbidden not in res["error_message"]
        assert forbidden not in caplog.text

    audit = (
        sqlite_db.query(AuditEvent)
        .filter(AuditEvent.correlation_id == "corr-redact-1")
        .one()
    )
    for forbidden in (
        "SG.top_secret_key_123",
        "super_jwt_token",
        "SK1234567890abcdef",
        "priya.nair@example.com",
        "+919876543210",
    ):
        assert forbidden not in (audit.reason or "")


def test_ai_communication_integration_safe_failure_metadata(sqlite_db, monkeypatch, caplog):
    class _FailingCommunicationService:
        def __init__(self, *args, **kwargs):
            pass

        def generate(self, *args, **kwargs):
            err = RuntimeError("Gemini gateway rate limit +919876543210 SG.secret_key")
            err.status_code = 429
            raise err

    orig_close = sqlite_db.close
    monkeypatch.setattr(sqlite_db, "close", lambda: None)

    integration = CommunicationIntegration(
        session_factory=lambda: sqlite_db,
        redis_client=SimpleNamespace(),
        service_factory=_FailingCommunicationService,
    )

    async def _direct_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    import app.services.ai.integrations.communication_integration as comm_mod

    monkeypatch.setattr(comm_mod.asyncio, "to_thread", _direct_to_thread)

    event = JobStatusEvent(
        job_id="77",
        tenant_id="tenant-a",
        from_status="OPEN",
        to_status="ASSIGNED",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="AC Repair",
        job_location="12 MG Road",
        technician_id="1",
        technician_name="Arjun",
        customer_id="cust-1",
        customer_name="Priya Nair",
        customer_phone="+919876543210",
        customer_email="priya@example.com",
        eta=None,
        notification_channels=["sms"],
    )

    caplog.set_level(logging.WARNING)
    token = correlation_id_ctx.set("corr-ai-77")
    try:
        with pytest.raises(CommunicationIntegrationError) as exc_info:
            _run_sync(
                integration.generate(
                    event=event,
                    recipient_type="customer",
                    channel="sms",
                    notification_type="assigned",
                )
            )
    finally:
        correlation_id_ctx.reset(token)
        monkeypatch.setattr(sqlite_db, "close", orig_close)

    assert exc_info.value.failure_category == "rate_limit"
    assert "+919876543210" not in caplog.text
    assert "SG.secret_key" not in caplog.text
    assert "corr-ai-77" in caplog.text
