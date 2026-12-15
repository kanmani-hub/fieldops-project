import asyncio
import logging
import os
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from twilio.base.exceptions import TwilioRestException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import (  # noqa: E402
    AuditEvent,
    Job,
    NotificationChannelDelivery,
    NotificationDelivery,
    Organization,
    Technician,
)
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import integration_logs as logs_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.google_maps_client import GoogleMapsClient  # noqa: E402
from app.services.integration_errors import IntegrationError  # noqa: E402
from app.services.integration_logs import (  # noqa: E402
    DEFAULT_INTEGRATION_LOGS_CONFIG,
    INTEGRATION_LOG_EVENTS,
    REQUIRED_INTEGRATION_LOG_FIELDS,
    AddIntegrationLogs,
    Add_integration_logs,
    add_integration_logs,
    build_integration_log_record,
    get_integration_logs_status,
    sanitize_log_extra,
    sanitize_log_text,
)
from app.services.integration_retry import (  # noqa: E402
    IntegrationRetryExecutor,
    IntegrationRetryPolicy,
)
from app.services.notification_services import SendGridEmailService  # noqa: E402
from app.services.sms import twilio_service as twilio_mod  # noqa: E402
from app.services.sms.twilio_service import TwilioSMSService  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _DummyRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, val, ex=None):
        self.data[key] = str(val)
        return True

    def setex(self, key, ttl, val):
        self.data[key] = str(val)

    def incr(self, key, amount=1):
        new_val = int(float(self.data.get(key, 0))) + int(amount)
        self.data[key] = str(new_val)
        return new_val


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Organization.__table__.create(bind=engine)
    Technician.__table__.create(bind=engine)
    Job.__table__.create(bind=engine)
    NotificationDelivery.__table__.create(bind=engine)
    NotificationChannelDelivery.__table__.create(bind=engine)
    AuditEvent.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        db.add(Organization(id="tenant-a", name="Tenant Alpha", slug="tenant-a"))
        db.commit()
        yield db
    finally:
        db.close()
        engine.dispose()


def test_integration_logs_canonical_contract_validation_and_reexports():
    expected = {
        "status": "ENABLED",
        "fields": ["provider", "operation", "status", "latency_ms", "correlation_id"],
    }
    assert DEFAULT_INTEGRATION_LOGS_CONFIG == expected
    assert list(REQUIRED_INTEGRATION_LOG_FIELDS) == expected["fields"]
    assert get_integration_logs_status() == expected
    assert add_integration_logs() == expected
    assert AddIntegrationLogs() == expected
    assert Add_integration_logs() == expected

    # Re-exported cleanly from notification, maps, sms, and fcm integration services
    assert notif_mod.add_integration_logs() == expected
    assert gmaps_mod.add_integration_logs() == expected
    assert twilio_mod.add_integration_logs() == expected
    assert fcm_mod.add_integration_logs() == expected

    detailed = add_integration_logs(
        tenant_id="tenant-a",
        entity_id="job-log-1",
        correlation_id="corr-logs-cfg",
        run_checks=True,
    )
    assert detailed["status"] == "ENABLED"
    assert detailed["fields"] == expected["fields"]
    assert detailed["tenant_id"] == "tenant-a"
    assert detailed["correlation_id"] == "corr-logs-cfg"
    assert detailed["config"]["secrets_and_pii_redacted"] is True
    assert detailed["config"]["retry_correlation_tracing_enabled"] is True

    # Invalid event/field validation
    with pytest.raises(ValueError):
        build_integration_log_record(
            event_name="invalid.event",
            provider="twilio",
            operation="send_sms",
            status="OK",
            latency_ms=10,
        )
    with pytest.raises(ValueError):
        build_integration_log_record(
            event_name="integration.call.succeeded",
            provider="",
            operation="send_sms",
            status="OK",
            latency_ms=10,
        )
    with pytest.raises(ValueError):
        build_integration_log_record(
            event_name="integration.call.succeeded",
            provider="twilio",
            operation="send_sms",
            status="OK",
            latency_ms="not-a-number",
        )


def test_secret_body_and_pii_redaction_in_log_sanitizer():
    clean = sanitize_log_text(
        "Failed calling https://user:pw@maps.googleapis.com?key=AIzaSecretLogKey999 "
        "email=alice.vip@example.com phone=+919876543210 coords=12.9756,77.6012 Bearer tok_abc123"
    )
    for forbidden in (
        "AIzaSecretLogKey999",
        "alice.vip@example.com",
        "+919876543210",
        "12.9756,77.6012",
        "tok_abc123",
        "user:pw@",
    ):
        assert forbidden not in clean

    filtered = sanitize_log_extra(
        {
            "provider": "twilio",
            "api_key": "SG.secret",
            "auth_token": "tok_secret",
            "body": "Confidential OTP 554433",
            "to_number": "+919876543210",
            "to_email": "bob@example.com",
            "origin": "12.91,77.61",
            "tenant_id": "tenant-a",
        }
    )
    assert filtered == {"provider": "twilio", "tenant_id": "tenant-a"}


def test_outbound_provider_logs_fields_events_and_no_pii_across_services(
    sqlite_db, monkeypatch, caplog
):
    redis = _DummyRedis()
    monkeypatch.setitem(globals(), "fake_redis", redis)

    # 1. Twilio SMS live send + failure logs exclude phone numbers & SMS bodies
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", ("AC" + "1122334455667788" + "9900aabbccddeeff"))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio_log_secret_token_999")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+919800000001")
    tw_svc = TwilioSMSService()
    tw_svc.redis = redis
    tw_svc.client = SimpleNamespace(
        http_client=SimpleNamespace(timeout=8.0),
        messages=SimpleNamespace(create=lambda **kw: SimpleNamespace(sid="SM112233445566778899", status="queued")),
    )

    with caplog.at_level(logging.INFO):
        res_sms = tw_svc.send_sms(
            "+919876543210",
            "Confidential OTP 994422 do not share",
            tenant_id="tenant-a",
            correlation_id="corr-sms-log-1",
        )
    assert res_sms.success is True

    # 2. SendGrid Email live send excludes recipient email, subject, HTML body & API key
    fake_sg = MagicMock()
    fake_sg.send.return_value = SimpleNamespace(status_code=202, headers={"x-message-id": "sg-msg-log-1"})
    sg_svc = SendGridEmailService(
        api_key="SG.LogSecretKey123456.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=fake_sg,
    )

    async def _fast_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(notif_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(fcm_mod.asyncio, "to_thread", _fast_to_thread)

    with caplog.at_level(logging.INFO):
        res_email = _run_sync(
            sg_svc.send_email(
                "vip.customer@example.com",
                "Private Appointment Subject",
                "<p>Confidential Body Payload 777</p>",
                tenant_id="tenant-a",
                correlation_id="corr-sg-log-1",
                job_id="701",
            )
        )
    assert res_email.success is True

    # 3. Google Maps Distance + Fallback logs omit coordinates & API key
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaLogSecretMapsKey123456")
    gmaps = GoogleMapsClient(redis_client=redis, tenant_id="tenant-a", entity_id="job-gm-log")

    class _TimeoutCtx:
        async def __aenter__(self):
            raise asyncio.TimeoutError("timeout ?key=AIzaLogSecretMapsKey123456")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            return _TimeoutCtx()

    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", _FakeSession)
    with caplog.at_level(logging.INFO):
        gmaps._log_api_call("12.9756,77.6012", "12.9352,77.6245", "OK", 42, "corr-gm-log-1")
        _run_sync(
            gmaps.calculate_distance_with_metadata(
                {"lat": 12.9756, "lng": 77.6012},
                {"lat": 12.9352, "lng": 77.6245},
                tenant_id="tenant-a",
                entity_id="job-gm-log",
                correlation_id="corr-gm-log-2",
            )
        )

    # 4. FCM Expo Push logs exclude raw push tokens
    tech = Technician(
        tech_id="tech-expo-log",
        tenant_id="tenant-a",
        technician_name="Push Log Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        fcm_token="ExponentPushToken[SecretPushTok1234567]",
        notification_preferences={"push_enabled": True},
    )
    job = Job(
        id=997,
        tenant_id="tenant-a",
        customer_name="Cust",
        location="MG Road",
        issue_description="Repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="ASSIGNED",
    )
    sqlite_db.add_all([tech, job])
    sqlite_db.commit()

    def _ok_post(*args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"data": {"status": "ok", "id": "expo-log-1"}}
        return resp

    monkeypatch.setattr(fcm_mod.requests, "post", _ok_post)
    with caplog.at_level(logging.INFO):
        push_res = _run_sync(
            fcm_mod.send_job_assignment_notification(
                sqlite_db,
                "997",
                "tenant-a",
                "AC Repair",
                "MG Road",
                ["tech-expo-log"],
                correlation_id="corr-fcm-log-1",
            )
        )
    assert push_res["sent"] == 1

    # Assert structured required fields & event_names present on emitted integration records
    structured = [rec for rec in caplog.records if hasattr(rec, "event_name")]
    corrs = {getattr(rec, "correlation_id", None) for rec in structured}
    assert {"corr-sms-log-1", "corr-sg-log-1", "corr-gm-log-1", "corr-gm-log-2", "corr-fcm-log-1"}.issubset(corrs)
    for rec in structured:
        assert rec.event_name in INTEGRATION_LOG_EVENTS
        for field_name in REQUIRED_INTEGRATION_LOG_FIELDS:
            assert hasattr(rec, field_name)
        assert isinstance(rec.latency_ms, int) and rec.latency_ms >= 0

    # Assert strict secret, body, and PII exclusion across ALL logs
    all_logs = caplog.text
    for sensitive in (
        "+919876543210",
        "Confidential OTP 994422",
        "twilio_log_secret_token_999",
        ("AC" + "1122334455667788" + "9900aabbccddeeff"),
        "vip.customer@example.com",
        "Private Appointment Subject",
        "Confidential Body Payload 777",
        "SG.LogSecretKey123456.abcdef",
        "AIzaLogSecretMapsKey123456",
        "12.9756",
        "77.6012",
        "SecretPushTok1234567",
    ):
        assert sensitive not in all_logs


def test_failures_traced_consistently_across_retries_with_correlation_id(sqlite_db, caplog):
    redis = _DummyRedis()
    executor = IntegrationRetryExecutor(
        IntegrationRetryPolicy("sms", max_attempts=3),
        db=sqlite_db,
        redis_client=redis,
        sleep_fn=lambda _d: None,
    )

    # 1. Transient failures recovering on attempt 3 preserve same correlation_id across retry chain
    calls = {"count": 0}

    def _flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise TimeoutError("Upstream timed out ?key=AIzaRetrySecret888")
        return {"ok": True}

    caplog.clear()
    with caplog.at_level(logging.INFO):
        res = executor.execute_sync(
            _flaky,
            provider="twilio",
            operation="send_sms",
            tenant_id="tenant-a",
            entity_id="job-trace-1",
            correlation_id="corr-retry-chain-1",
        )
    assert res == {"ok": True}

    trace_records = [
        rec
        for rec in caplog.records
        if getattr(rec, "correlation_id", None) == "corr-retry-chain-1"
        and hasattr(rec, "event_name")
    ]
    events = [rec.event_name for rec in trace_records]
    assert events == [
        "integration.call.retried",
        "integration.call.retried",
        "integration.call.succeeded",
    ]
    attempts = [rec.attempt for rec in trace_records]
    assert attempts == [1, 2, 3]
    assert "AIzaRetrySecret888" not in caplog.text

    # 2. Exhausted failures trace retries -> terminal failure with same correlation_id
    caplog.clear()
    with caplog.at_level(logging.INFO):
        with pytest.raises(IntegrationError):
            executor.execute_sync(
                lambda: (_ for _ in ()).throw(ConnectionError("Network down Bearer secret_tok_xyz")),
                provider="sendgrid",
                operation="send_email",
                tenant_id="tenant-a",
                entity_id="job-trace-2",
                correlation_id="corr-retry-fail-2",
            )

    fail_records = [
        rec
        for rec in caplog.records
        if getattr(rec, "correlation_id", None) == "corr-retry-fail-2"
        and hasattr(rec, "event_name")
    ]
    fail_events = [rec.event_name for rec in fail_records]
    assert fail_events == [
        "integration.call.retried",
        "integration.call.retried",
        "integration.call.failed",
    ]
    assert fail_records[-1].status == "FAILED"
    assert fail_records[-1].attempt == 3
    assert "secret_tok_xyz" not in caplog.text
