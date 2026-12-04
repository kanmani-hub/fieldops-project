import logging
import os
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from twilio.base.exceptions import TwilioRestException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks as tasks_mod  # noqa: E402
from app.models import (  # noqa: E402
    AuditEvent,
    Job,
    NotificationChannelDelivery,
    NotificationDelivery,
    Organization,
    Technician,
)
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import integration_retry as retry_mod  # noqa: E402
from app.services.integration_errors import (  # noqa: E402
    IntegrationError,
    IntegrationErrorCategory,
)
from app.services.integration_retry import (  # noqa: E402
    DEFAULT_CLASS_MAX_ATTEMPTS,
    DEFAULT_INTEGRATION_RETRY_CONFIG,
    AddRetryMechanism,
    Add_retry_mechanism,
    IntegrationRetryExecutor,
    IntegrationRetryPolicy,
    add_retry_mechanism,
    get_integration_retry_config,
    get_integration_retry_status,
)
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

    def expire(self, key, ttl):
        return True

    def delete(self, key):
        self.data.pop(key, None)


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
        db.add(Organization(id="tenant-b", name="Tenant Beta", slug="tenant-b"))
        db.commit()
        yield db
    finally:
        db.close()
        engine.dispose()


def test_integration_retry_canonical_contract_class_bounds_and_task_exports():
    expected = {"status": "CONFIGURED", "max_attempts": 3}
    assert DEFAULT_INTEGRATION_RETRY_CONFIG == expected
    assert get_integration_retry_status() == expected
    assert add_retry_mechanism() == expected
    assert AddRetryMechanism() == expected
    assert Add_retry_mechanism() == expected
    assert tasks_mod.add_retry_mechanism_task() == expected
    assert fcm_mod.DEFAULT_INTEGRATION_RETRY_CONFIG == expected

    ai_cfg = get_integration_retry_config(
        integration_class="ai_communication",
        tenant_id="tenant-a",
        correlation_id="corr-ai-cfg",
    )
    assert ai_cfg["max_attempts"] == DEFAULT_CLASS_MAX_ATTEMPTS["ai_communication"] == 2
    assert ai_cfg["backoff_schedule_seconds"] == [1.0, 2.0]
    assert "TIMEOUT" in ai_cfg["retryable_categories"]
    assert "AUTH" not in ai_cfg["retryable_categories"]
    assert "VALIDATION" not in ai_cfg["retryable_categories"]

    with pytest.raises(ValueError):
        IntegrationRetryPolicy("sms", max_attempts=0)
    with pytest.raises(ValueError):
        IntegrationRetryPolicy("sms", max_attempts=99)


def test_retry_only_retryable_errors_and_respects_idempotency():
    redis = _DummyRedis()
    sleeps = []
    executor = IntegrationRetryExecutor(
        IntegrationRetryPolicy("sms", max_attempts=3),
        redis_client=redis,
        sleep_fn=sleeps.append,
    )

    # 1. Transient TimeoutError retries up to max_attempts=3 and recovers on attempt 3
    attempts = {"count": 0}

    def _flaky_call():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise TimeoutError("transient timeout")
        return {"sent": True, "sid": "SM123"}

    res = executor.execute_sync(
        _flaky_call,
        provider="twilio",
        operation="send_sms",
        tenant_id="tenant-a",
        entity_id="job-101",
        correlation_id="corr-retry-ok",
        idempotency_key="idem-sms-101",
    )
    assert res == {"sent": True, "sid": "SM123"}
    assert attempts["count"] == 3
    assert sleeps == [1.0, 2.0]
    assert int(redis.get("metrics:integration_retry_attempts_total:sms")) == 3
    assert int(redis.get("metrics:integration_retry_retries_total:sms")) == 2

    # 2. Idempotency replay avoids repeating side effects for the same tenant + idempotency_key
    replay = executor.execute_sync(
        _flaky_call,
        provider="twilio",
        operation="send_sms",
        tenant_id="tenant-a",
        entity_id="job-101",
        correlation_id="corr-retry-replay",
        idempotency_key="idem-sms-101",
    )
    assert replay["duplicate"] is True
    assert replay["idempotent_replay"] is True
    assert replay["sid"] == "SM123"
    assert attempts["count"] == 3  # Callable NOT re-invoked!

    # Different tenant with same idempotency_key executes independently (tenant isolation)
    tenant_b_calls = {"count": 0}

    def _tenant_b_call():
        tenant_b_calls["count"] += 1
        return {"sent": True, "sid": "SM999"}

    res_b = executor.execute_sync(
        _tenant_b_call,
        provider="twilio",
        operation="send_sms",
        tenant_id="tenant-b",
        entity_id="job-201",
        idempotency_key="idem-sms-101",
    )
    assert res_b["sid"] == "SM999"
    assert tenant_b_calls["count"] == 1

    # 3. Non-retryable VALIDATION error fails IMMEDIATELY on attempt 1 without sleeping/retrying
    perm_attempts = {"count": 0}
    sleeps.clear()

    def _invalid_input():
        perm_attempts["count"] += 1
        raise ValueError("invalid phone format secret=RawSecret99")

    with pytest.raises(IntegrationError) as val_exc:
        executor.execute_sync(
            _invalid_input,
            provider="twilio",
            operation="send_sms",
            tenant_id="tenant-a",
            correlation_id="corr-perm-val",
        )
    assert val_exc.value.category == IntegrationErrorCategory.VALIDATION
    assert perm_attempts["count"] == 1
    assert sleeps == []
    assert "RawSecret99" not in val_exc.value.safe_message


def test_terminal_failure_persists_durable_state_without_corrupting_job_or_leaking_secrets(
    sqlite_db, caplog
):
    redis = _DummyRedis()
    secret = "AIzaTerminalLeakKey777"
    tech = Technician(
        tech_id="tech-rt-1",
        tenant_id="tenant-a",
        technician_name="Arjun",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        technician_status="AVAILABLE",
    )
    job = Job(
        id=971,
        tenant_id="tenant-a",
        customer_name="Customer",
        location="MG Road",
        issue_description="AC Service",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="EN_ROUTE",
    )
    delivery = NotificationDelivery(
        id=5001,
        tech_id="tech-rt-1",
        tenant_id="tenant-a",
        job_id=971,
        status="pending",
    )
    sqlite_db.add_all([tech, job, delivery])
    sqlite_db.commit()

    executor = IntegrationRetryExecutor(
        IntegrationRetryPolicy("maps", max_attempts=3),
        db=sqlite_db,
        redis_client=redis,
        sleep_fn=lambda _: None,
    )
    attempts = {"count": 0}

    def _always_timeout():
        attempts["count"] += 1
        raise TimeoutError(f"gateway timeout ?key={secret}")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(IntegrationError) as term_exc:
            executor.execute_sync(
                _always_timeout,
                provider="google_maps",
                operation="get_route",
                tenant_id="tenant-a",
                entity_id="971",
                correlation_id="corr-term-1",
                delivery_id=5001,
                technician_id="tech-rt-1",
                job_id="971",
            )

    assert attempts["count"] == 3
    assert term_exc.value.category == IntegrationErrorCategory.TIMEOUT
    assert int(redis.get("metrics:integration_retry_terminal_total:maps")) == 1
    assert secret not in str(term_exc.value.to_public_dict())
    assert secret not in caplog.text

    sqlite_db.expire_all()
    persisted_delivery = sqlite_db.query(NotificationDelivery).filter(NotificationDelivery.id == 5001).first()
    assert persisted_delivery.status == "failed"
    assert secret not in (persisted_delivery.error_message or "")

    persisted_audit = (
        sqlite_db.query(AuditEvent)
        .filter(AuditEvent.tenant_id == "tenant-a", AuditEvent.event_type == "INTEGRATION_TERMINAL_FAILURE")
        .first()
    )
    assert persisted_audit is not None
    assert persisted_audit.new_status == "TERMINAL_FAILED"
    assert persisted_audit.correlation_id == "corr-term-1"
    assert persisted_audit.details["error_category"] == "TIMEOUT"
    assert persisted_audit.details["attempts_used"] == 3
    assert secret not in (persisted_audit.reason or "")

    # Job durable state stays untouched
    assert sqlite_db.query(Job).filter(Job.id == 971).first().status == "EN_ROUTE"


def test_twilio_and_fcm_boundaries_use_bounded_retry_mechanism(sqlite_db, monkeypatch):
    # 1. TwilioSMSService._send_with_retry retries 503 up to max_retries and recovers cleanly
    redis = _DummyRedis()
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", ("AC" + "0" * 32))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test_auth_token_for_unit_test")
    with patch("app.redis_client.get_redis_client", return_value=redis):
        svc = TwilioSMSService()
    sms_calls = {"count": 0}

    def _create_msg(**kwargs):
        sms_calls["count"] += 1
        if sms_calls["count"] < 2:
            raise TwilioRestException(503, "/Messages", msg="Service unavailable")
        return SimpleNamespace(sid="SM-OK-1", status="queued")

    svc.client = SimpleNamespace(messages=SimpleNamespace(create=_create_msg))
    sleeps = []
    monkeypatch.setattr("app.services.sms.twilio_service.time.sleep", sleeps.append)

    msg = svc._send_with_retry("Test SMS", "+15005550006", "+919876543210", max_retries=3)
    assert msg.sid == "SM-OK-1"
    assert sms_calls["count"] == 2
    assert sleeps == [1.0]

    # Permanent Twilio 400 fails on first attempt without retrying
    sms_perm_calls = {"count": 0}

    def _bad_sms(**kwargs):
        sms_perm_calls["count"] += 1
        raise TwilioRestException(400, "/Messages", msg="Invalid number")

    svc.client = SimpleNamespace(messages=SimpleNamespace(create=_bad_sms))
    with pytest.raises(TwilioRestException):
        svc._send_with_retry("Test SMS", "+15005550006", "+919876543210", max_retries=3)
    assert sms_perm_calls["count"] == 1

    # 2. FCM Expo push path retries HTTP 503 cleanly and persists delivery
    tech = Technician(
        tech_id="tech-fcm-retry",
        tenant_id="tenant-a",
        technician_name="Push Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        fcm_token="ExponentPushToken[validtoken1234567890]",
        notification_preferences={"push_enabled": True},
    )
    job = Job(
        id=981,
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

    push_attempts = {"count": 0}

    def _fake_requests_post(*args, **kwargs):
        push_attempts["count"] += 1
        if push_attempts["count"] == 1:
            resp = requests.Response()
            resp.status_code = 503
            err = requests.HTTPError("503 Server Error")
            err.response = resp
            raise err
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None
        ok_resp.json.return_value = {"data": {"status": "ok", "id": "expo-ticket-1"}}
        return ok_resp

    async def _fake_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _fake_sleep(_delay):
        return None

    monkeypatch.setattr(fcm_mod.asyncio, "to_thread", _fake_to_thread)
    monkeypatch.setattr(fcm_mod.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(fcm_mod.requests, "post", _fake_requests_post)

    with patch("app.redis_client.get_redis_client", return_value=redis):
        summary = _run_sync(
            fcm_mod.send_job_assignment_notification(
                sqlite_db,
                "981",
                "tenant-a",
                "AC Repair",
                "MG Road",
                ["tech-fcm-retry"],
                max_retries=3,
            )
        )

    assert push_attempts["count"] == 2
    assert summary["sent"] == 1
    assert summary["failed"] == 0
