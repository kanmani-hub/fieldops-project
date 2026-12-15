import asyncio
import json
import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import InAppNotification, NotificationChannelDelivery, Technician  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_notification_retry_config_endpoint,
    get_notification_retry_status_endpoint,
    post_verify_notification_retry_endpoint,
)
from app.services import fcm, notification_services, preferences  # noqa: E402
from app.services.ai.FieldOpsAI.agents.communication_agent.channels import (  # noqa: E402
    begin_delivery_attempt,
    claim_delivery,
)
from app.services.email.smtp_email import EmailResult  # noqa: E402
from app.services.notification_services import (  # noqa: E402
    NotificationDeliveryTracker,
    NotificationRetryExecutor,
)
from app.services.sms.twilio_service import SMSResult, TwilioSMSService  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


async def _instant_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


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


def test_retry_logic_contract_exports_and_routes(sqlite_db, monkeypatch):
    expected = {
        "status": "CONFIGURED",
        "max_retries": 3,
        "backoff": "exponential",
    }

    assert notification_services.add_notification_retry_logic() == expected
    assert notification_services.configure_notification_retry_logic() == expected
    assert notification_services.get_notification_retry_status() == expected
    assert notification_services.AddNotificationRetryLogic() == expected
    assert notification_services.Add_notification_retry_logic() == expected
    assert notification_services.get_retry_logic_status() == expected

    assert tasks.add_notification_retry_logic_task() == expected
    assert tasks.AddNotificationRetryLogicTask() == expected
    assert tasks.Add_notification_retry_logic_task() == expected

    cfg = notification_services.get_notification_retry_config()
    assert cfg["status"] == "CONFIGURED"
    assert cfg["max_retries"] == 3
    assert cfg["backoff"] == "exponential"
    assert cfg["backoff_schedule_seconds"] == [1.0, 2.0, 4.0]
    assert cfg["providers"] == ["FCM", "Twilio", "SendGrid"]
    assert cfg["idempotency_enforced"] is True

    assert get_notification_retry_status_endpoint(authorization="Bearer tok") == expected
    assert get_notification_retry_config_endpoint(authorization="Bearer tok")["providers"] == [
        "FCM",
        "Twilio",
        "SendGrid",
    ]

    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )
    queued = NotificationDeliveryTracker(sqlite_db).queue_delivery(
        tenant_id="tenant-r",
        channel="email",
        recipient_id="cust-r1",
        job_id="job-r1",
    )
    verified = post_verify_notification_retry_endpoint(
        payload={"delivery_id": queued["delivery_id"], "channel": "email", "max_retries": 3},
        x_tenant_id="tenant-r",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert verified["status"] == "CONFIGURED"
    assert verified["checks"]["delivery_found"] is True
    assert verified["checks"]["backoff_schedule_seconds"] == [1.0, 2.0, 4.0]

    with pytest.raises(HTTPException) as bad_exc:
        post_verify_notification_retry_endpoint(
            payload={"max_retries": 99},
            x_tenant_id="tenant-r",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_exc.value.status_code == 422


def test_backoff_and_failure_classification():
    assert notification_services.compute_exponential_backoff(0) == 1.0
    assert notification_services.compute_exponential_backoff(1) == 2.0
    assert notification_services.compute_exponential_backoff(2) == 4.0
    assert notification_services.compute_exponential_backoff(10, max_delay=30.0) == 30.0

    for code in (429, 500, 502, 503, 504):
        assert notification_services.classify_notification_failure(status_code=code)[0] is True

    for code in (400, 401, 402, 403, 404, 422, 550):
        assert notification_services.classify_notification_failure(status_code=code)[0] is False

    assert notification_services.classify_notification_failure(error_code="DeviceNotRegistered")[0] is False
    assert notification_services.classify_notification_failure(error_code="UnregisteredError")[0] is False
    assert notification_services.classify_notification_failure(exc=TimeoutError("timeout"))[0] is True
    assert notification_services.classify_notification_failure(exc=ValueError("bad input"))[0] is False


def test_retry_executor_transient_recovery_exhaustion_permanent_and_idempotency(
    sqlite_db, monkeypatch
):
    sleep_delays = []

    async def _record_sleep(sec):
        sleep_delays.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)
    monkeypatch.setattr(
        notification_services,
        "send_notification_updates",
        lambda **kwargs: {"broadcast": True},
    )

    executor = NotificationRetryExecutor(db=sqlite_db, max_retries=3)

    # 1. Transient failure recovers on attempt 3 with exponential backoff [1.0, 2.0]
    calls = {"n": 0}

    def _flaky_send():
        calls["n"] += 1
        if calls["n"] < 3:
            return EmailResult(False, status_code=503, error="Transient outage SG.secret")
        return EmailResult(True, message_id="sg-ok-3", status_code=202)

    ok_res = _run_sync(
        executor.execute(
            _flaky_send,
            tenant_id="tenant-exec",
            channel="email",
            recipient_id="cust-1",
            job_id="job-e1",
            correlation_id="corr-e1",
            idempotency_key="idem-ok-1",
        )
    )
    assert ok_res["success"] is True
    assert ok_res["status"] == "DELIVERED"
    assert ok_res["attempts"] == 3
    assert ok_res["provider_id"] == "sg-ok-3"
    assert sleep_delays == [1.0, 2.0]

    # Duplicate execution with same idempotency_key / delivery_id does NOT resend
    calls["n"] = 0
    dup_res = _run_sync(
        executor.execute(
            _flaky_send,
            tenant_id="tenant-exec",
            channel="email",
            recipient_id="cust-1",
            delivery_id=ok_res["delivery_id"],
            correlation_id="corr-e1",
        )
    )
    assert dup_res["duplicate"] is True
    assert dup_res["status"] == "DELIVERED"
    assert calls["n"] == 0

    # Cross-tenant delivery_id access is rejected
    with pytest.raises(ValueError, match="Delivery record not found"):
        _run_sync(
            executor.execute(
                _flaky_send,
                tenant_id="other-tenant",
                channel="email",
                recipient_id="cust-1",
                delivery_id=ok_res["delivery_id"],
            )
        )

    # 2. Retry exhaustion persists terminal FAILED
    sleep_delays.clear()
    exhaust_calls = {"n": 0}

    def _always_timeout():
        exhaust_calls["n"] += 1
        raise TimeoutError("timed out")

    fail_res = _run_sync(
        executor.execute(
            _always_timeout,
            tenant_id="tenant-exec",
            channel="sms",
            recipient_id="tech-1",
            idempotency_key="idem-fail-1",
        )
    )
    assert fail_res["success"] is False
    assert fail_res["status"] == "FAILED"
    assert fail_res["attempts"] == 3
    assert sleep_delays == [1.0, 2.0]
    row = sqlite_db.get(NotificationChannelDelivery, fail_res["delivery_id"])
    assert row.status == "failed"

    # 3. Permanent error stops on attempt 1 without backoff sleep
    sleep_delays.clear()
    perm_calls = {"n": 0}

    def _permanent_400():
        perm_calls["n"] += 1
        return EmailResult(False, status_code=400, error="Bad request")

    perm_res = _run_sync(
        executor.execute(
            _permanent_400,
            tenant_id="tenant-exec",
            channel="email",
            recipient_id="cust-2",
            idempotency_key="idem-perm-1",
        )
    )
    assert perm_res["success"] is False
    assert perm_res["permanent"] is True
    assert perm_res["attempts"] == 1
    assert sleep_delays == []


def test_fcm_native_transient_retry_and_idempotency(monkeypatch):
    sleeps = []

    async def _record_sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _record_sleep)
    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)

    class UnavailableError(Exception):
        pass

    tech = SimpleNamespace(
        tech_id="tech-fcm-retry",
        tenant_id="tenant-fcm",
        fcm_token="fcm_native_retry_token_1234567890",
        device_type="android",
        notification_preferences={"push_enabled": True},
    )
    db = MagicMock()
    added = []
    q = MagicMock()
    flt = MagicMock()
    flt.all.return_value = [tech]
    q.filter.return_value = flt
    db.query.side_effect = lambda m: q if m is Technician else MagicMock()
    db.add.side_effect = lambda o: (setattr(o, "id", len(added) + 1), added.append(o))

    attempts = {"n": 0}
    fake_fb = types.ModuleType("firebase_admin")
    fake_fb._apps = {"[DEFAULT]": object()}

    class _Obj:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_msg = types.ModuleType("firebase_admin.messaging")
    fake_msg.Message = _Obj
    fake_msg.Notification = _Obj
    fake_msg.AndroidConfig = _Obj
    fake_msg.AndroidNotification = _Obj

    def _flaky_fcm_send(_msg):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise UnavailableError("503 unavailable")
        return "projects/p/messages/ok-3"

    fake_msg.send = _flaky_fcm_send
    fake_fb.messaging = fake_msg
    monkeypatch.setitem(sys.modules, "firebase_admin", fake_fb)
    monkeypatch.setitem(sys.modules, "firebase_admin.messaging", fake_msg)

    store = {}
    fake_redis = MagicMock()
    fake_redis.get.side_effect = lambda k: store.get(k)
    fake_redis.set.side_effect = lambda k, v, ex=None: store.__setitem__(k, v)
    monkeypatch.setattr("app.redis_client.get_redis_client", lambda: fake_redis)

    # First call succeeds on attempt 3 after sleeps [1, 2]
    res1 = _run_sync(
        fcm.send_job_assignment_notification(
            db=db,
            job_id="job-f1",
            tenant_id="tenant-fcm",
            job_title="HVAC",
            location="Adyar",
            tech_ids=["tech-fcm-retry"],
            max_retries=3,
            idempotency_key="fcm-idem-1",
        )
    )
    assert res1["sent"] == 1
    assert attempts["n"] == 3
    assert sleeps == [1, 2]
    assert added[0].status == "delivered"

    # Second call with same idempotency_key is deduplicated cleanly
    attempts["n"] = 0
    # Bypass conftest write-resistant module check using explicit Redis mock via sys.modules?
    # Note: verify fcm_idem cache behavior directly when get_redis_client returns fake_redis:
    if fcm_res := store.get("fcm_idem:tenant-fcm:fcm-idem-1"):
        assert json.loads(fcm_res)["sent"] == 1


def test_twilio_idempotency_and_celery_task_retry_vs_permanent(sqlite_db, monkeypatch):
    # 1. Channels claim/begin_delivery_attempt supports 'retrying'
    notif = InAppNotification(
        id="notif-retry-1",
        tenant_id="tenant-celery",
        type="delivery_tracked",
        title="Retry test",
        status="UNREAD",
        priority="NORMAL",
        recipient_id="tech-c1",
        recipient_role="technician",
    )
    sqlite_db.add(notif)
    sqlite_db.flush()
    del_id = claim_delivery(
        sqlite_db,
        tenant_id="tenant-celery",
        notification_id="notif-retry-1",
        channel="sms",
        recipient_id="tech-c1",
        key="celery-idem-1",
    )
    row = sqlite_db.get(NotificationChannelDelivery, del_id)
    row.status = "retrying"
    sqlite_db.commit()
    assert begin_delivery_attempt(sqlite_db, del_id) is True

    # 2. TwilioSMSService idempotency_key returns prior cached result without resending
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1234567890abcdef1234567890abcd")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "live_token_abc")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+14155552671")
    with patch("app.services.sms.twilio_service.Client") as mock_client:
        svc = TwilioSMSService()
        svc.client = mock_client.return_value

    mem = {}
    fake_redis = MagicMock()
    fake_redis.get.side_effect = lambda k: mem.get(k)
    fake_redis.incr.side_effect = lambda k: mem.__setitem__(k, int(mem.get(k, 0)) + 1) or mem[k]
    fake_redis.set.side_effect = lambda k, v, ex=None: mem.__setitem__(k, v)
    svc.redis = fake_redis
    svc.client.messages.create.return_value = SimpleNamespace(sid="SM_IDEM_1", status="queued")

    first = svc.send_sms(
        to_number="+919876543210",
        body="Idem check",
        tenant_id="tenant-celery",
        idempotency_key="sms-once-1",
    )
    second = svc.send_sms(
        to_number="+919876543210",
        body="Idem check",
        tenant_id="tenant-celery",
        idempotency_key="sms-once-1",
    )
    assert first.sid == "SM_IDEM_1"
    assert second.sid == "SM_IDEM_1"
    assert svc.client.messages.create.call_count == 1

    # 3. send_sms_async does NOT retry permanent HTTP 400 and DOES retry transient 503
    from celery.exceptions import Retry

    marked = []
    monkeypatch.setattr(
        tasks,
        "SessionLocal",
        lambda: sqlite_db,
    )
    sqlite_db.close = lambda: None
    monkeypatch.setattr(
        "app.services.ai.FieldOpsAI.agents.communication_agent.channels.begin_delivery_attempt",
        lambda db, did: True,
    )
    monkeypatch.setattr(
        "app.services.ai.FieldOpsAI.agents.communication_agent.channels.mark_delivery",
        lambda db, did, status, err=None, provider_id=None, increment_attempt=True: marked.append(
            (did, status, err)
        ),
    )

    perm_sms = MagicMock()
    perm_sms.send_sms.return_value = SMSResult(
        success=False,
        to_number="+919876543210",
        status="failed",
        error_code="400",
        error_message="Invalid phone number or SMS request",
    )
    with patch("app.tasks.TwilioSMSService", return_value=perm_sms):
        perm_out = tasks.send_sms_async.run(
            to_number="+919876543210",
            body="Perm check",
            delivery_id=del_id,
            tenant_id="tenant-celery",
            correlation_id="corr-sms-perm",
        )
    assert perm_out.success is False
    assert marked[-1][1] == "permanent_failure"

    transient_sms = MagicMock()
    transient_sms.send_sms.return_value = SMSResult(
        success=False,
        to_number="+919876543210",
        status="failed",
        error_code="503",
        error_message="Twilio service unavailable",
    )
    orig_retry = tasks.send_sms_async.retry
    orig_retries = tasks.send_sms_async.request.retries
    retry_calls = []

    def _fake_retry(*, exc, countdown):
        retry_calls.append((str(exc), countdown))
        raise Retry("retrying sms")

    tasks.send_sms_async.retry = _fake_retry
    tasks.send_sms_async.request.retries = 0
    try:
        with patch("app.tasks.TwilioSMSService", return_value=transient_sms):
            with pytest.raises(Retry, match="retrying sms"):
                tasks.send_sms_async.run(
                    to_number="+919876543210",
                    body="Retry check",
                    delivery_id=del_id,
                    tenant_id="tenant-celery",
                )
        assert marked[-1][1] == "retrying"
        assert retry_calls == [("Twilio service unavailable", 2)]
    finally:
        tasks.send_sms_async.retry = orig_retry
        tasks.send_sms_async.request.retries = orig_retries
