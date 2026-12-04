import asyncio
import logging
import os
import sys
import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import (  # noqa: E402
    Job,
    NotificationDelivery,
    Organization,
    Technician,
)
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import integration_timeouts as timeout_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.google_maps_client import GoogleMapsClient  # noqa: E402
from app.services.integration_errors import (  # noqa: E402
    IntegrationError,
    IntegrationErrorCategory,
)
from app.services.integration_timeouts import (  # noqa: E402
    DEFAULT_PROVIDER_TIMEOUT_CONFIG,
    MAX_PROVIDER_TIMEOUT_SECONDS,
    MIN_PROVIDER_TIMEOUT_SECONDS,
    PROVIDER_OPERATION_TIMEOUTS,
    AddProviderTimeoutHandling,
    Add_provider_timeout_handling,
    add_provider_timeout_handling,
    convert_timeout_to_state,
    ensure_no_open_db_transaction,
    execute_with_provider_timeout_async,
    execute_with_provider_timeout_sync,
    get_provider_timeout_metrics,
    get_provider_timeout_status,
    resolve_provider_timeout,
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


def test_provider_timeout_canonical_contract_and_reexports():
    expected = {"status": "CONFIGURED", "timeout_policy": "bounded_per_provider"}
    assert DEFAULT_PROVIDER_TIMEOUT_CONFIG == expected
    assert get_provider_timeout_status() == expected
    assert add_provider_timeout_handling() == expected
    assert AddProviderTimeoutHandling() == expected
    assert Add_provider_timeout_handling() == expected

    # Re-exported cleanly from all three target integration services
    assert gmaps_mod.add_provider_timeout_handling() == expected
    assert notif_mod.add_provider_timeout_handling() == expected
    assert twilio_mod.add_provider_timeout_handling() == expected

    detailed = add_provider_timeout_handling(
        provider="google_maps",
        operation="route_optimization",
        tenant_id="tenant-a",
        entity_id="job-101",
        correlation_id="corr-timeout-contract",
        run_checks=True,
    )
    assert detailed["status"] == "CONFIGURED"
    assert detailed["timeout_policy"] == "bounded_per_provider"
    assert detailed["effective_timeout_seconds"] == PROVIDER_OPERATION_TIMEOUTS["google_maps"]["route_optimization"] == 8.0
    assert detailed["tenant_id"] == "tenant-a"
    assert detailed["entity_id"] == "job-101"
    assert detailed["correlation_id"] == "corr-timeout-contract"
    assert detailed["config"]["db_transaction_held_during_provider_wait"] is False
    assert detailed["config"]["timeout_metrics_enabled"] is True


def test_operation_specific_timeouts_and_validation(monkeypatch):
    # Distinct operation-specific timeout defaults per provider
    assert resolve_provider_timeout("google_maps", "distance") == 2.0
    assert resolve_provider_timeout("google_maps", "distance_matrix") == 4.0
    assert resolve_provider_timeout("google_maps", "travel_time") == 4.0
    assert resolve_provider_timeout("google_maps", "geocode") == 5.0
    assert resolve_provider_timeout("google_maps", "route_optimization") == 8.0
    assert resolve_provider_timeout("twilio", "send_sms") == 8.0
    assert resolve_provider_timeout("twilio", "lookup") == 5.0
    assert resolve_provider_timeout("sendgrid", "send_email") == 10.0
    assert resolve_provider_timeout("expo", "send_push") == 10.0

    # GoogleMapsClient honors operation-specific timeouts & explicit cap
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaTestTimeoutKey12345")
    gmaps_default = GoogleMapsClient(redis_client=_DummyRedis(), tenant_id="tenant-a")
    assert gmaps_default.get_operation_timeout("distance") == 2.0
    assert gmaps_default.get_operation_timeout("distance_matrix") == 4.0
    assert gmaps_default.get_operation_timeout("geocode") == 5.0
    assert gmaps_default.get_operation_timeout("route_optimization") == 8.0

    gmaps_strict = GoogleMapsClient(redis_client=_DummyRedis(), timeout_seconds=1.5, tenant_id="tenant-a")
    assert gmaps_strict.get_operation_timeout("distance") == 1.5
    assert gmaps_strict.get_operation_timeout("route_optimization") == 1.5

    # Invalid inputs rejected with ValueError
    with pytest.raises(ValueError):
        resolve_provider_timeout("", "distance")
    with pytest.raises(ValueError):
        resolve_provider_timeout("twilio", "send_sms", override_seconds=MIN_PROVIDER_TIMEOUT_SECONDS - 0.1)
    with pytest.raises(ValueError):
        resolve_provider_timeout("twilio", "send_sms", override_seconds=MAX_PROVIDER_TIMEOUT_SECONDS + 5.0)
    with pytest.raises(ValueError):
        resolve_provider_timeout("sendgrid", "send_email", override_seconds=float("nan"))
    with pytest.raises(ValueError):
        resolve_provider_timeout("sendgrid", "send_email", override_seconds=float("inf"))


def test_timeout_conversion_metrics_secret_redaction_and_wall_clock_enforcement(caplog):
    redis = _DummyRedis()

    # Controlled RETRY vs FALLBACK vs TERMINAL_TIMEOUT state conversion
    retry_state = convert_timeout_to_state(
        TimeoutError("Connect timed out https://maps.googleapis.com?key=AIzaSuperSecret999"),
        provider="google_maps",
        operation="distance",
        attempt=1,
        max_attempts=3,
        fallback_available=True,
        tenant_id="tenant-a",
        entity_id="job-1",
        correlation_id="corr-conv-1",
    )
    assert retry_state["state"] == "RETRY"
    assert retry_state["retryable"] is True
    assert retry_state["fallback_used"] is False
    assert retry_state["http_status"] == 504
    assert "AIzaSuperSecret999" not in str(retry_state["error"].to_public_dict())

    fallback_state = convert_timeout_to_state(
        TimeoutError("timed out"),
        provider="google_maps",
        operation="distance",
        attempt=3,
        max_attempts=3,
        fallback_available=True,
        tenant_id="tenant-a",
        correlation_id="corr-conv-2",
    )
    assert fallback_state["state"] == "FALLBACK"
    assert fallback_state["retryable"] is False
    assert fallback_state["fallback_used"] is True
    assert fallback_state["terminal"] is True

    # Wall-clock timeout enforcement turns a hung blocking provider call into controlled fallback & records metrics
    def _hung_provider(_timeout_s):
        time.sleep(1.0)
        return {"source": "live"}

    with caplog.at_level(logging.WARNING, logger="fieldops"):
        res = execute_with_provider_timeout_sync(
            _hung_provider,
            provider="google_maps",
            operation="distance",
            timeout_seconds=0.25,
            redis_client=redis,
            attempt=2,
            max_attempts=2,
            fallback_available=True,
            on_timeout_fallback=lambda outcome: {
                "source": "haversine_fallback",
                "confidence": "LOW",
                "state": outcome["state"],
                "tenant_id": outcome["tenant_id"],
            },
            tenant_id="tenant-a",
            entity_id="job-300",
            correlation_id="corr-wall-timeout",
            enforce_wall_clock=True,
        )

    assert res["source"] == "haversine_fallback"
    assert res["confidence"] == "LOW"
    assert res["state"] == "FALLBACK"
    assert res["tenant_id"] == "tenant-a"

    metrics_a = get_provider_timeout_metrics(
        redis, provider="google_maps", operation="distance", tenant_id="tenant-a"
    )
    assert metrics_a["timeouts_total"] == 1
    assert metrics_a["provider_timeouts"] == 1
    assert metrics_a["operation_timeouts"] == 1
    assert metrics_a["tenant_timeouts"] == 1

    # Tenant isolation check on metrics
    metrics_b = get_provider_timeout_metrics(
        redis, provider="google_maps", operation="distance", tenant_id="tenant-b"
    )
    assert metrics_b["tenant_timeouts"] == 0


def test_db_transactions_not_held_open_during_provider_waits(sqlite_db):
    redis = _DummyRedis()

    # 1. Read query leaves an implicit SQLAlchemy transaction open; guard releases it BEFORE waiting on provider
    sqlite_db.query(Organization).filter(Organization.id == "tenant-a").first()
    assert sqlite_db.in_transaction() is True

    observed_in_tx = []

    def _provider_check(_timeout_s):
        observed_in_tx.append(sqlite_db.in_transaction())
        return {"ok": True}

    out = execute_with_provider_timeout_sync(
        _provider_check,
        provider="twilio",
        operation="send_sms",
        db=sqlite_db,
        redis_client=redis,
        tenant_id="tenant-a",
        correlation_id="corr-db-release",
    )
    assert out == {"ok": True}
    assert observed_in_tx == [False]
    assert sqlite_db.in_transaction() is False

    # 2. Uncommitted ORM writes are explicitly blocked from being held open during external waits
    sqlite_db.add(
        Job(
            id=990,
            tenant_id="tenant-a",
            customer_name="Cust",
            location="MG Road",
            issue_description="AC Issue",
            priority="HIGH",
            service_type="HVAC",
            contact_number="+919876543210",
            preferred_service_date=date(2026, 12, 12),
            status="OPEN",
        )
    )
    with pytest.raises(RuntimeError, match="uncommitted database transaction"):
        ensure_no_open_db_transaction(
            sqlite_db,
            provider="sendgrid",
            operation="send_email",
            tenant_id="tenant-a",
            correlation_id="corr-dirty-tx",
        )
    sqlite_db.rollback()


def test_google_maps_sendgrid_twilio_and_fcm_timeout_boundaries(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    monkeypatch.setitem(globals(), "fake_redis", redis)

    # 1. GoogleMapsClient.calculate_distance converts asyncio.TimeoutError -> Haversine fallback & records metrics
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaMapsTimeoutKey999")
    gmaps = GoogleMapsClient(redis_client=redis, tenant_id="tenant-a", entity_id="job-gm-1")

    class _TimeoutCtx:
        async def __aenter__(self):
            raise asyncio.TimeoutError("Maps socket timed out")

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
    dist_res = _run_sync(
        gmaps.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            tenant_id="tenant-a",
            entity_id="job-gm-1",
            correlation_id="corr-gmaps-to",
        )
    )
    assert dist_res["fallback_used"] is True
    assert dist_res["confidence"] == "LOW"
    assert dist_res["source"] == "haversine"
    assert int(redis.get("metrics:maps_api_failures_by_reason:timeout")) == 1
    assert int(redis.get("metrics:provider_timeouts_by_op:google_maps:distance")) == 1

    # 2. SendGridEmailService records timeout metrics cleanly and handles timeouts with bounded retries
    fake_sg_client = MagicMock()
    fake_sg_client.send.side_effect = TimeoutError("SendGrid read timed out")
    sg_svc = SendGridEmailService(
        api_key="SG.unit_test_secret_12345.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=fake_sg_client,
        max_retries=2,
        timeout_seconds=1.5,
    )
    assert sg_svc.timeout_seconds == 1.5

    async def _fast_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _fast_sleep(_d):
        return None

    monkeypatch.setattr(notif_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(notif_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(notif_mod, "get_redis_client", lambda: redis)

    sg_res = _run_sync(
        sg_svc.send_email(
            "customer@example.com",
            "Technician Update",
            "<p>On the way</p>",
            tenant_id="tenant-a",
            correlation_id="corr-sg-to",
            job_id="991",
        )
    )
    assert sg_res.success is False
    assert sg_res.status_code == 503
    assert int(redis.get("metrics:provider_timeouts_by_op:sendgrid:send_email")) == 2

    # 3. TwilioSMSService sets HTTP client timeout, retries TimeoutError cleanly, and records timeout metric
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", ("AC" + "0" * 32))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test_auth_token_for_unit_test")
    monkeypatch.setenv("TWILIO_TIMEOUT_SECONDS", "6.5")
    with patch("app.redis_client.get_redis_client", return_value=redis):
        tw_svc = TwilioSMSService()
    assert tw_svc.timeout_seconds == 6.5
    assert tw_svc.client.http_client.timeout == 6.5

    tw_calls = {"count": 0}

    def _tw_create(**kwargs):
        tw_calls["count"] += 1
        if tw_calls["count"] == 1:
            raise TimeoutError("Twilio request timed out")
        return SimpleNamespace(sid="SM-TO-RECOVER", status="queued")

    tw_svc.client = SimpleNamespace(
        http_client=SimpleNamespace(timeout=6.5),
        messages=SimpleNamespace(create=_tw_create),
    )
    monkeypatch.setattr(twilio_mod.time, "sleep", lambda _d: None)
    tw_msg = tw_svc._send_with_retry(
        "Timeout recovery test",
        "+15005550006",
        "+919876543210",
        max_retries=3,
        timeout_seconds=4.5,
        tenant_id="tenant-a",
        entity_id="job-992",
        correlation_id="corr-tw-to",
    )
    assert tw_msg.sid == "SM-TO-RECOVER"
    assert tw_svc.client.http_client.timeout == 4.5
    assert int(redis.get("metrics:provider_timeouts_by_op:twilio:send_sms")) == 1

    # 4. FCM Expo push path releases DB read transaction before waiting on remote HTTP push
    tech = Technician(
        tech_id="tech-fcm-to",
        tenant_id="tenant-a",
        technician_name="Timeout Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        fcm_token="ExponentPushToken[timeouttoken12345]",
        notification_preferences={"push_enabled": True},
    )
    job = Job(
        id=993,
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

    seen_http_timeout = []
    seen_db_tx_state = []

    def _fake_expo_post(*args, **kwargs):
        seen_http_timeout.append(kwargs.get("timeout"))
        seen_db_tx_state.append(sqlite_db.in_transaction())
        raise requests.ReadTimeout("Expo read timed out")

    monkeypatch.setattr(fcm_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(fcm_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(fcm_mod.requests, "post", _fake_expo_post)

    with patch("app.redis_client.get_redis_client", return_value=redis):
        fcm_summary = _run_sync(
            fcm_mod.send_job_assignment_notification(
                sqlite_db,
                "993",
                "tenant-a",
                "AC Repair",
                "MG Road",
                ["tech-fcm-to"],
                max_retries=2,
            )
        )
    assert fcm_summary["sent"] == 0
    assert fcm_summary["failed"] == 1
    assert seen_http_timeout == [10.0, 10.0]
    assert seen_db_tx_state == [False, False]
    assert int(redis.get("metrics:provider_timeouts_by_op:expo:send_push")) == 2
