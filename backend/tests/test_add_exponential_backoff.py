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
from app.services.integration_errors import (  # noqa: E402
    IntegrationError,
    IntegrationErrorCategory,
)
from app.services.integration_retry import (  # noqa: E402
    DEFAULT_BACKOFF_STRATEGY,
    DEFAULT_EXPONENTIAL_BACKOFF_CONFIG,
    MAX_ALLOWED_BACKOFF_DELAY_SECONDS,
    AddExponentialBackoff,
    Add_exponential_backoff,
    ExponentialBackoffPolicy,
    IntegrationRetryExecutor,
    IntegrationRetryPolicy,
    add_exponential_backoff,
    compute_exponential_backoff_with_jitter,
    get_exponential_backoff_config,
    get_exponential_backoff_status,
)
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
        db.add(Organization(id="tenant-b", name="Tenant Beta", slug="tenant-b"))
        db.commit()
        yield db
    finally:
        db.close()
        engine.dispose()


def test_exponential_backoff_canonical_contract_and_task_exports():
    expected = {"status": "CONFIGURED", "strategy": "exponential_with_jitter"}
    assert DEFAULT_EXPONENTIAL_BACKOFF_CONFIG == expected
    assert get_exponential_backoff_status() == expected
    assert add_exponential_backoff() == expected
    assert AddExponentialBackoff() == expected
    assert Add_exponential_backoff() == expected
    assert tasks_mod.add_exponential_backoff_task() == expected
    assert tasks_mod.AddExponentialBackoffTask() == expected
    assert tasks_mod.Add_exponential_backoff_task() == expected
    assert fcm_mod.DEFAULT_EXPONENTIAL_BACKOFF_CONFIG == expected
    assert twilio_mod.DEFAULT_EXPONENTIAL_BACKOFF_CONFIG == expected

    detailed = add_exponential_backoff(
        integration_class="sms",
        max_attempts=4,
        base_delay_seconds=1.0,
        max_delay_seconds=5.0,
        tenant_id="tenant-a",
        entity_id="job-500",
        correlation_id="corr-exp-1",
        run_checks=True,
    )
    assert detailed["status"] == "CONFIGURED"
    assert detailed["strategy"] == DEFAULT_BACKOFF_STRATEGY
    assert detailed["tenant_id"] == "tenant-a"
    assert detailed["entity_id"] == "job-500"
    assert detailed["correlation_id"] == "corr-exp-1"
    cfg = detailed["config"]
    assert cfg["bounded_no_infinite_retries"] is True
    assert cfg["deterministic_schedule_seconds"] == [1.0, 2.0, 4.0, 5.0]
    assert all(0.0 <= d <= 5.0 for d in cfg["jittered_sample_schedule_seconds"])


def test_exponential_growth_max_cap_and_concurrent_jitter_spread():
    # Exponential growth without jitter strictly increases until max_delay_seconds cap
    det_policy = IntegrationRetryPolicy(
        "maps",
        max_attempts=5,
        base_delay_seconds=1.0,
        max_delay_seconds=6.0,
        multiplier=2.0,
        jitter=False,
    )
    assert [det_policy.compute_backoff(i) for i in range(1, 6)] == [1.0, 2.0, 4.0, 6.0, 6.0]
    # Even extraordinarily high attempt numbers do not overflow and remain strictly capped
    assert det_policy.compute_backoff(1000) == 6.0

    # Concurrent workloads with equal & full & bounded jitter produce varied spread and never exceed cap
    for mode in ("equal", "full", "bounded"):
        jitter_policy = ExponentialBackoffPolicy(
            "sms",
            max_attempts=5,
            base_delay_seconds=1.0,
            max_delay_seconds=6.0,
            multiplier=2.0,
            jitter=True,
            jitter_mode=mode,
            jitter_ratio=0.25,
        )
        attempt3_samples = [jitter_policy.compute_backoff(3) for _ in range(30)]
        assert len(set(attempt3_samples)) > 1
        assert all(0.0 <= d <= 6.0 for d in attempt3_samples)
        if mode == "equal":
            assert all(2.0 <= d <= 4.0 for d in attempt3_samples)

        high_attempt_samples = [jitter_policy.compute_backoff(10) for _ in range(25)]
        assert all(0.0 <= d <= 6.0 for d in high_attempt_samples)

    # Deterministic injectable RNG produces exact expected values
    fixed_rng_delay = compute_exponential_backoff_with_jitter(
        3,
        base_delay_seconds=1.0,
        max_delay_seconds=10.0,
        jitter=True,
        jitter_mode="equal",
        random_fn=lambda lo, hi: (lo + hi) / 2.0,
    )
    # Attempt 3 raw = 4.0 -> equal jitter floor=2.0, range=(0.0, 2.0), midpoint=1.0 -> 3.0
    assert fixed_rng_delay == 3.0


def test_invalid_backoff_inputs_rejected():
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", base_delay_seconds=-1.0)
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", max_delay_seconds=MAX_ALLOWED_BACKOFF_DELAY_SECONDS + 1.0)
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", base_delay_seconds=5.0, max_delay_seconds=2.0)
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", multiplier=1.0)
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", jitter_mode="invalid_mode")
    with pytest.raises(ValueError):
        ExponentialBackoffPolicy("sms", jitter_ratio=1.5)
    policy = ExponentialBackoffPolicy("sms")
    with pytest.raises(ValueError):
        policy.compute_backoff(0)


def test_bounded_termination_metrics_logging_and_secret_redaction(sqlite_db, caplog):
    redis = _DummyRedis()
    sleeps = []
    # Deterministic non-degenerate jitter progression
    policy = ExponentialBackoffPolicy(
        "sms",
        max_attempts=4,
        base_delay_seconds=1.0,
        max_delay_seconds=3.0,
        multiplier=2.0,
        jitter=True,
        jitter_mode="equal",
        random_fn=lambda lo, hi: hi * 0.5,
    )
    executor = IntegrationRetryExecutor(policy, db=sqlite_db, redis_client=redis, sleep_fn=sleeps.append)

    calls = {"count": 0}

    def _always_timeout():
        calls["count"] += 1
        raise TimeoutError("Provider timeout token=Bearer super_secret_token_999 api_key=AIzaSecretKey123")

    with caplog.at_level(logging.WARNING, logger="fieldops"):
        with pytest.raises(IntegrationError) as exc_info:
            executor.execute_sync(
                _always_timeout,
                provider="twilio",
                operation="send_sms",
                tenant_id="tenant-a",
                entity_id="job-888",
                job_id="888",
                correlation_id="corr-exp-term",
            )

    # Bounded termination: stops cleanly at max_attempts=4 with 3 sleep intervals (never infinite)
    assert calls["count"] == 4
    assert len(sleeps) == 3
    # With equal jitter at hi*0.5: attempt1(1.0)->0.75, attempt2(2.0)->1.5, attempt3(capped 3.0)->2.25
    assert sleeps == [0.75, 1.5, 2.25]
    assert all(0.0 < s <= 3.0 for s in sleeps)

    assert exc_info.value.category == IntegrationErrorCategory.TIMEOUT
    assert "super_secret_token_999" not in exc_info.value.safe_message
    assert "AIzaSecretKey123" not in exc_info.value.safe_message
    assert "super_secret_token_999" not in caplog.text
    assert "AIzaSecretKey123" not in caplog.text
    assert int(redis.get("metrics:integration_retry_retries_total:sms")) == 3
    assert int(redis.get("metrics:integration_retry_backoff_delay_ms_total:sms")) == 4500

    audit = sqlite_db.query(AuditEvent).filter(AuditEvent.correlation_id == "corr-exp-term").first()
    assert audit is not None
    assert audit.tenant_id == "tenant-a"
    assert audit.event_type == "INTEGRATION_TERMINAL_FAILURE"
    assert "super_secret_token_999" not in (audit.reason or "")

    # Permanent failures never sleep/retry
    perm_sleeps = []
    perm_exec = IntegrationRetryExecutor(
        ExponentialBackoffPolicy("sms", max_attempts=4),
        db=sqlite_db,
        redis_client=redis,
        sleep_fn=perm_sleeps.append,
    )
    with pytest.raises(IntegrationError):
        perm_exec.execute_sync(
            lambda: (_ for _ in ()).throw(ValueError("invalid payload")),
            provider="twilio",
            operation="send_sms",
            tenant_id="tenant-b",
            correlation_id="corr-perm-exp",
        )
    assert perm_sleeps == []


def test_async_provider_and_twilio_fcm_jitter_integration(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    async_sleeps = []

    async def _fake_async_sleep(delay):
        async_sleeps.append(delay)

    async_exec = IntegrationRetryExecutor(
        ExponentialBackoffPolicy(
            "maps",
            max_attempts=3,
            base_delay_seconds=1.0,
            max_delay_seconds=2.5,
            jitter_mode="equal",
            random_fn=lambda lo, hi: hi * 0.6,
        ),
        redis_client=redis,
        sleep_fn=_fake_async_sleep,
    )
    attempts = {"count": 0}

    async def _flaky_async():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ConnectionError("network glitch")
        return {"ok": True}

    res = _run_sync(
        async_exec.execute_async(
            _flaky_async,
            provider="google_maps",
            operation="distance_matrix",
            tenant_id="tenant-a",
            correlation_id="corr-async-exp",
        )
    )
    assert res == {"ok": True}
    assert attempts["count"] == 3
    # attempt1(1.0)->0.5+0.5*0.6=0.8; attempt2(2.0)->1.0+1.0*0.6=1.6
    assert async_sleeps == [0.8, 1.6]

    # Twilio _send_with_retry supports bounded jittered backoff
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", ("AC" + "0" * 32))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test_auth_token_for_unit_test")
    with patch("app.redis_client.get_redis_client", return_value=redis):
        svc = TwilioSMSService()
    twilio_calls = {"count": 0}

    def _create_sms(**kwargs):
        twilio_calls["count"] += 1
        if twilio_calls["count"] < 3:
            raise TwilioRestException(429, "/Messages", msg="Rate limited")
        return SimpleNamespace(sid="SM-EXP-1", status="queued")

    svc.client = SimpleNamespace(messages=SimpleNamespace(create=_create_sms))
    twilio_sleeps = []
    monkeypatch.setattr("app.services.sms.twilio_service.time.sleep", twilio_sleeps.append)
    msg = svc._send_with_retry(
        "Test SMS",
        "+15005550006",
        "+919876543210",
        max_retries=3,
        jitter=True,
        max_delay_seconds=2.0,
    )
    assert msg.sid == "SM-EXP-1"
    assert len(twilio_sleeps) == 2
    assert all(0.0 < s <= 2.0 for s in twilio_sleeps)

    # FCM Expo path supports jitter=True cleanly
    tech = Technician(
        tech_id="tech-exp-fcm",
        tenant_id="tenant-a",
        technician_name="Push Exp Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        fcm_token="ExponentPushToken[expvalidtoken12345]",
        notification_preferences={"push_enabled": True},
    )
    job = Job(
        id=985,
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

    fcm_attempts = {"count": 0}

    def _fake_post(*args, **kwargs):
        fcm_attempts["count"] += 1
        if fcm_attempts["count"] == 1:
            resp = requests.Response()
            resp.status_code = 503
            err = requests.HTTPError("503 Unavailable")
            err.response = resp
            raise err
        ok = MagicMock()
        ok.raise_for_status.return_value = None
        ok.json.return_value = {"data": {"status": "ok", "id": "expo-exp-1"}}
        return ok

    async def _to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    fcm_sleeps = []

    async def _fcm_sleep(delay):
        fcm_sleeps.append(delay)

    monkeypatch.setattr(fcm_mod.asyncio, "to_thread", _to_thread)
    monkeypatch.setattr(fcm_mod.asyncio, "sleep", _fcm_sleep)
    monkeypatch.setattr(fcm_mod.requests, "post", _fake_post)
    with patch("app.redis_client.get_redis_client", return_value=redis):
        fcm_summary = _run_sync(
            fcm_mod.send_job_assignment_notification(
                sqlite_db,
                "985",
                "tenant-a",
                "AC Repair",
                "MG Road",
                ["tech-exp-fcm"],
                max_retries=3,
                jitter=True,
            )
        )
    assert fcm_summary["sent"] == 1
    assert fcm_attempts["count"] == 2
    assert len(fcm_sleeps) == 1
    assert 0.5 <= fcm_sleeps[0] <= 1.0
