import asyncio
import json
import os
import sys
from datetime import date
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from twilio.base.exceptions import TwilioRestException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import secret as secret_mod  # noqa: E402
from app.models import (  # noqa: E402
    AuditEvent,
    InAppNotification,
    Job,
    NotificationChannelDelivery,
    NotificationDelivery,
    Organization,
    Technician,
)
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import mock_providers as mock_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.google_maps_client import GoogleMapsClient  # noqa: E402
from app.services.mock_providers import (  # noqa: E402
    DEFAULT_MOCK_PROVIDERS_CONFIG,
    MOCK_PROVIDER_NAMES,
    MOCK_SCENARIOS,
    AddMockProvidersForTesting,
    Add_mock_providers_for_testing,
    MockFCMProvider,
    MockGoogleMapsProvider,
    MockProviderConfigurationError,
    MockProviderProductionError,
    MockSendGridProvider,
    MockTwilioProvider,
    add_mock_providers_for_testing,
    assert_mock_providers_allowed,
    create_mock_providers,
    get_mock_providers_status,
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

    def delete(self, key):
        self.data.pop(key, None)

    def expire(self, key, ttl):
        return True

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
    InAppNotification.__table__.create(bind=engine)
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


def test_mock_providers_canonical_contract_fixtures_and_reexports(
    mock_providers,
    mock_fcm_provider,
    mock_twilio_provider,
    mock_sendgrid_provider,
    mock_google_maps_provider,
    monkeypatch,
):
    # Canonical non-prod env check
    monkeypatch.setenv("APP_ENV", "test")
    expected = {
        "status": "AVAILABLE",
        "mock_providers": ["FCM", "Twilio", "SendGrid", "GoogleMaps"],
    }
    assert DEFAULT_MOCK_PROVIDERS_CONFIG == expected
    assert list(MOCK_PROVIDER_NAMES) == expected["mock_providers"]
    assert get_mock_providers_status() == expected
    assert add_mock_providers_for_testing() == expected
    assert AddMockProvidersForTesting() == expected
    assert Add_mock_providers_for_testing() == expected

    # Re-exports across provider service boundaries
    assert fcm_mod.add_mock_providers_for_testing() == expected
    assert twilio_mod.add_mock_providers_for_testing() == expected
    assert notif_mod.add_mock_providers_for_testing() == expected
    assert gmaps_mod.add_mock_providers_for_testing() == expected

    # Conftest fixtures instantiate deterministic provider doubles cleanly
    assert isinstance(mock_fcm_provider, MockFCMProvider)
    assert isinstance(mock_twilio_provider, MockTwilioProvider)
    assert isinstance(mock_sendgrid_provider, MockSendGridProvider)
    assert isinstance(mock_google_maps_provider, MockGoogleMapsProvider)
    assert set(mock_providers.as_dict().keys()) == set(MOCK_PROVIDER_NAMES)


def test_explicit_test_config_and_production_blocking_guardrails():
    # 1. Requires explicit test config when neither explicit_test_config nor FIELDOPS_USE_MOCK_PROVIDERS is set
    with pytest.raises(MockProviderConfigurationError):
        assert_mock_providers_allowed(env={"APP_ENV": "development"}, explicit_test_config=None)
    with pytest.raises(MockProviderConfigurationError):
        create_mock_providers(env={"APP_ENV": "test"}, explicit_test_config=False)

    # Works cleanly when FIELDOPS_USE_MOCK_PROVIDERS=true in non-production
    allowed = assert_mock_providers_allowed(
        env={"APP_ENV": "test", "FIELDOPS_USE_MOCK_PROVIDERS": "true"},
        explicit_test_config=None,
    )
    assert allowed["allowed"] is True
    assert allowed["production"] is False

    # 2. Strictly blocked in production/staging even if FIELDOPS_USE_MOCK_PROVIDERS=true or explicit_test_config=True
    for prod_env in ("production", "staging"):
        with pytest.raises(MockProviderProductionError):
            create_mock_providers(
                env={"APP_ENV": prod_env, "FIELDOPS_USE_MOCK_PROVIDERS": "true"},
                explicit_test_config=True,
            )
        with pytest.raises(MockProviderProductionError):
            MockFCMProvider(env={"APP_ENV": prod_env}, explicit_test_config=True)
        with pytest.raises(MockProviderProductionError):
            add_mock_providers_for_testing(env={"APP_ENV": prod_env})

    # 3. Runtime startup secret validation blocks FIELDOPS_USE_MOCK_PROVIDERS=true in production
    prod_runtime_env = {
        "APP_ENV": "production",
        "JWT_SECRET": "a_very_secure_production_jwt_secret_key_value_123",
        "DATA_ENCRYPTION_KEY": "a_very_secure_production_data_encryption_key_123",
        "DATABASE_URL": "postgresql://app:s3curePass@db.internal:5432/fieldops",
        "FIELDOPS_USE_MOCK_PROVIDERS": "true",
    }
    with pytest.raises(RuntimeError, match="FIELDOPS_USE_MOCK_PROVIDERS"):
        secret_mod.validate_runtime_secrets(env=prod_runtime_env)

    # Invalid scenario rejected
    with pytest.raises(ValueError):
        MockTwilioProvider(scenario="nonexistent_scenario", explicit_test_config=True)


def test_fcm_and_twilio_mock_providers_cover_all_five_deterministic_scenarios(
    sqlite_db, monkeypatch
):
    redis = _DummyRedis()
    monkeypatch.setitem(globals(), "fake_redis", redis)

    async def _fast_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _fast_sleep(_d):
        return None

    # --- A. FCM Mock Provider Scenarios ---
    tech = Technician(
        tech_id="tech-mock-fcm",
        tenant_id="tenant-a",
        technician_name="Mock Push Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        fcm_token="ExponentPushToken[mockvalidtoken123456]",
        notification_preferences={"push_enabled": True},
    )
    job = Job(
        id=998,
        tenant_id="tenant-a",
        customer_name="Cust",
        location="MG Road",
        issue_description="Repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 15),
        status="ASSIGNED",
    )
    sqlite_db.add_all([tech, job])
    sqlite_db.commit()

    monkeypatch.setattr(fcm_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(fcm_mod.asyncio, "sleep", _fast_sleep)

    # 1) success
    mock_fcm = MockFCMProvider(scenario="success", tenant_id="tenant-a", correlation_id="corr-fcm-mock")
    monkeypatch.setattr(fcm_mod.requests, "post", mock_fcm.post)
    ok_fcm = _run_sync(
        fcm_mod.send_job_assignment_notification(
            sqlite_db, "998", "tenant-a", "AC Repair", "MG Road", ["tech-mock-fcm"], correlation_id="corr-fcm-ok"
        )
    )
    assert ok_fcm["sent"] == 1
    assert ok_fcm["failed"] == 0

    # 2) transient timeout -> retry -> deterministic recovery
    flaky_fcm = MockFCMProvider(scenario_sequence=["timeout", "success"], tenant_id="tenant-a")
    monkeypatch.setattr(fcm_mod.requests, "post", flaky_fcm.post)
    recovered_fcm = _run_sync(
        fcm_mod.send_job_assignment_notification(
            sqlite_db, "998", "tenant-a", "AC Repair", "MG Road", ["tech-mock-fcm"], max_retries=3
        )
    )
    assert recovered_fcm["sent"] == 1
    assert len(flaky_fcm.calls) == 2

    # 3) rate_limit (429 exhausted), malformed_response, permanent_failure (400 no retry)
    for bad_scenario, retries, expected_calls in (
        ("rate_limit", 2, 2),
        ("malformed_response", 2, 1),
        ("permanent_failure", 3, 1),
    ):
        bad_fcm = MockFCMProvider(scenario=bad_scenario, tenant_id="tenant-a")
        monkeypatch.setattr(fcm_mod.requests, "post", bad_fcm.post)
        res = _run_sync(
            fcm_mod.send_job_assignment_notification(
                sqlite_db, "998", "tenant-a", "AC Repair", "MG Road", ["tech-mock-fcm"], max_retries=retries
            )
        )
        assert res["sent"] == 0
        assert res["failed"] == 1
        assert len(bad_fcm.calls) == expected_calls

    # --- B. Twilio Mock Provider Scenarios ---
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", ("AC" + "0" * 32))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test_auth_token_for_unit_test")
    monkeypatch.setattr(twilio_mod.time, "sleep", lambda _d: None)
    tw_svc = TwilioSMSService()
    tw_svc.redis = redis

    # 1) success (deterministic SID)
    tw_ok = MockTwilioProvider(scenario="success", tenant_id="tenant-a")
    tw_svc.client = tw_ok
    msg_ok = tw_svc._send_with_retry("Mock SMS", "+15005550006", "+919876543210", max_retries=3)
    assert msg_ok.sid == f"SM{1:032d}"
    assert msg_ok.status == "queued"

    # 2) rate_limit -> retry -> deterministic recovery
    tw_retry = MockTwilioProvider(scenario_sequence=["rate_limit", "success"], tenant_id="tenant-a")
    tw_svc.client = tw_retry
    msg_rec = tw_svc._send_with_retry("Mock SMS", "+15005550006", "+919876543210", max_retries=3)
    assert msg_rec.status == "queued"
    assert len(tw_retry.calls) == 2

    # 3) timeout, permanent_failure (400 no retry), malformed_response
    tw_to = MockTwilioProvider(scenario="timeout")
    tw_svc.client = tw_to
    with pytest.raises(TimeoutError):
        tw_svc._send_with_retry("Mock SMS", "+15005550006", "+919876543210", max_retries=2)
    assert len(tw_to.calls) == 2

    tw_perm = MockTwilioProvider(scenario="permanent_failure")
    tw_svc.client = tw_perm
    with pytest.raises(TwilioRestException):
        tw_svc._send_with_retry("Mock SMS", "+15005550006", "+919876543210", max_retries=3)
    assert len(tw_perm.calls) == 1

    tw_mal = MockTwilioProvider(scenario="malformed_response")
    tw_svc.client = tw_mal
    mal_msg = tw_svc._send_with_retry("Mock SMS", "+15005550006", "+919876543210", max_retries=2)
    assert mal_msg.sid is None
    assert mal_msg.unexpected is True


def test_sendgrid_and_google_maps_mock_providers_cover_all_five_deterministic_scenarios(
    monkeypatch,
):
    redis = _DummyRedis()

    async def _fast_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _fast_sleep(_d):
        return None

    monkeypatch.setattr(notif_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(notif_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(notif_mod, "get_redis_client", lambda: redis)

    # --- C. SendGrid Mock Provider Scenarios ---
    sg_ok = MockSendGridProvider(scenario="success")
    svc_ok = SendGridEmailService(
        api_key="SG.UnitTestSecretKey123.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=sg_ok,
        max_retries=3,
    )
    res_ok = _run_sync(
        svc_ok.send_email("cust@example.com", "Mock Subj", "<p>Hi</p>", tenant_id="tenant-a", correlation_id="corr-sg-m1")
    )
    assert res_ok.success is True
    assert res_ok.message_id == "mock-sg-msg-001"
    assert res_ok.status_code == 202

    # rate_limit then recovery
    sg_rl = MockSendGridProvider(scenario_sequence=["rate_limit", "success"])
    svc_rl = SendGridEmailService(
        api_key="SG.UnitTestSecretKey123.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=sg_rl,
        max_retries=3,
    )
    assert _run_sync(svc_rl.send_email("cust@example.com", "Mock", "<p>Hi</p>", tenant_id="tenant-a")).success is True
    assert len(sg_rl.calls) == 2

    # timeout, malformed_response, permanent_failure
    for scen, exp_calls in (("timeout", 2), ("malformed_response", 2), ("permanent_failure", 1)):
        sg_err = MockSendGridProvider(scenario=scen)
        svc_err = SendGridEmailService(
            api_key="SG.UnitTestSecretKey123.abcdef",
            from_email="noreply@fieldops.io",
            test_mode=False,
            client=sg_err,
            max_retries=2,
        )
        res_err = _run_sync(svc_err.send_email("cust@example.com", "Mock", "<p>Hi</p>", tenant_id="tenant-a"))
        assert res_err.success is False
        assert len(sg_err.calls) == exp_calls

    # --- D. GoogleMaps Mock Provider Scenarios ---
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaMockMapsTestKey12345")

    gm_ok = MockGoogleMapsProvider(scenario="success")
    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", gm_ok.build_aiohttp_session_factory())
    gmaps_client = GoogleMapsClient(redis_client=redis, tenant_id="tenant-a", entity_id="job-gm-mock")
    dist_ok = _run_sync(
        gmaps_client.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            tenant_id="tenant-a",
            correlation_id="corr-gm-mock-ok",
        )
    )
    assert dist_ok["distance_km"] == 5.25
    assert dist_ok["source"] == "google_maps"
    assert dist_ok["confidence"] == "HIGH"

    for scen in ("timeout", "rate_limit", "malformed_response", "permanent_failure"):
        local_redis = _DummyRedis()
        gm_bad = MockGoogleMapsProvider(scenario=scen)
        monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", gm_bad.build_aiohttp_session_factory())
        client_bad = GoogleMapsClient(redis_client=local_redis, tenant_id="tenant-a", entity_id="job-gm-bad")
        dist_fb = _run_sync(
            client_bad.calculate_distance_with_metadata(
                {"lat": 12.9352, "lng": 77.6245},
                {"lat": 12.9716, "lng": 77.5946},
                tenant_id="tenant-a",
                correlation_id=f"corr-gm-{scen}",
            )
        )
        assert dist_fb["fallback_used"] is True
        assert dist_fb["confidence"] == "LOW"
        assert dist_fb["source"] == "haversine"
