import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from twilio.base.exceptions import TwilioRestException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import SMSDelivery, Technician  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_twilio_sms_verification_config_endpoint,
    get_twilio_sms_verification_status_endpoint,
    post_verify_twilio_sms_integration_endpoint,
    send_sms_notification,
)
from app.services import notification_services, preferences, twilio_sms  # noqa: E402
from app.services.notification_services import JobStatusEvent, NotificationRouter  # noqa: E402
from app.services.sms import twilio_service as twilio_mod  # noqa: E402
from app.services.sms.twilio_service import SMSResult, TwilioSMSService  # noqa: E402


def _run_sync(coro):
    """Drive pure-async coroutines without opening a ProactorEventLoop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def incr(self, key):
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = str(val)
        return val

    def expire(self, key, ttl):
        self.ttls[key] = ttl
        return True

    def set(self, key, val, ex=None):
        self.store[key] = val
        if ex is not None:
            self.ttls[key] = ex
        return True

    def pipeline(self):
        ops = []
        parent = self

        class _Pipe:
            def incr(self, k):
                ops.append(("incr", k))
                return self

            def expire(self, k, ttl):
                ops.append(("expire", k, ttl))
                return self

            def execute(self):
                out = []
                for op in ops:
                    if op[0] == "incr":
                        out.append(parent.incr(op[1]))
                    elif op[0] == "expire":
                        out.append(parent.expire(op[1], op[2]))
                return out

        return _Pipe()


def test_twilio_sms_verification_contract_and_exports():
    expected = {
        "status": "VERIFIED",
        "provider": "Twilio",
        "channel": "sms",
    }

    assert twilio_mod.verify_twilio_sms_integration() == expected
    assert twilio_mod.get_twilio_sms_verification_status() == expected
    assert twilio_mod.VerifyTwilioSMSIntegration() == expected
    assert twilio_mod.Verify_twilio_sms_integration() == expected
    assert twilio_mod.verify_twilio_sms_status() == expected
    assert twilio_mod.verify_sms_integration() == expected

    assert twilio_sms.verify_twilio_sms_integration() == expected
    assert notification_services.verify_twilio_sms_integration() == expected
    assert notification_services.get_twilio_sms_verification_status() == expected
    assert tasks.verify_twilio_sms_integration_task() == expected
    assert tasks.VerifyTwilioSMSIntegrationTask() == expected
    assert tasks.Verify_twilio_sms_integration_task() == expected

    cfg = twilio_mod.get_twilio_sms_verification_config()
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "Twilio"
    assert cfg["channel"] == "sms"
    assert cfg["sms_max_length"] == 160
    assert cfg["max_retries"] == 3
    assert cfg["rate_limit_max_per_minute"] == 5
    assert cfg["delivery_ttl_seconds"] == 86400
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"


def test_twilio_credential_validation_masks_secrets_and_phone(monkeypatch):
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1234567890abcdef1234567890abcd")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "super_secret_twilio_token_value")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+14155552671")

    cred_status = twilio_mod.validate_twilio_credentials()
    assert cred_status["mode"] == "live"
    assert cred_status["credentials_valid"] is True
    assert cred_status["account_sid_valid_format"] is True
    assert cred_status["auth_token_configured"] is True
    assert cred_status["sender_valid"] is True

    serialized = json.dumps(cred_status)
    assert "super_secret_twilio_token_value" not in serialized
    assert "AC1234567890abcdef1234567890abcd" not in serialized
    assert "+14155552671" not in serialized
    assert cred_status["account_sid_masked"] == "AC12...abcd"
    assert cred_status["sender_masked"] == "+141***71"

    # Dummy auth token in live mode fails validation cleanly
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "dummy_auth_token")
    bad_cred = twilio_mod.validate_twilio_credentials()
    assert bad_cred["credentials_valid"] is False
    assert "TWILIO_AUTH_TOKEN" in bad_cred["validation_error"]

    # Invalid sender E.164 fails validation cleanly
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "real_secret_token_xyz")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "bad-number")
    bad_sender = twilio_mod.validate_twilio_credentials()
    assert bad_sender["credentials_valid"] is False
    assert bad_sender["sender_valid"] is False


def test_phone_e164_and_160_char_limits_and_dry_run_test_modes(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setenv("TWILIO_DRY_RUN", "true")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+14155552671")

    service = TwilioSMSService()
    service.redis = fake_redis

    assert service.client is None
    assert service.validate_phone_number("9876543210") == "+919876543210"
    assert service.validate_phone_number("+14155552671") == "+14155552671"
    with pytest.raises(ValueError, match="Invalid phone number"):
        service.validate_phone_number("12345")

    with pytest.raises(ValueError, match="cannot be empty"):
        service.send_sms(to_number="+919876543210", body="   ")

    with pytest.raises(ValueError, match="160"):
        service.send_sms(to_number="+919876543210", body="a" * 161)

    dry_res = service.send_sms(
        to_number="9876543210",
        body="a" * 160,
        tenant_id="tenant-dry",
        correlation_id="corr-dry",
    )
    assert dry_res.success is True
    assert dry_res.status == "dry-run"
    assert dry_res.sid is None
    assert dry_res.to_number == "+919876543210"
    assert not any(k.startswith("sms_delivery:") for k in fake_redis.store)

    # Test mode
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "true")
    test_service = TwilioSMSService()
    test_service.redis = fake_redis

    test_res = test_service.send_sms(to_number="9876543210", body="Test mode check")
    assert test_res.success is True
    assert test_res.status == "test"
    assert test_res.sid is None

    # Template generator enforces <= 160 chars even with long inputs
    tpl = twilio_sms.generate_sms_template(
        job_title="Very Long Emergency Transformer Replacement Job",
        address="1234 Very Long Street Name, Anna Nagar West, Chennai 600040",
        priority="URGENT",
        job_id="12345678-90ab-cdef",
    )
    assert len(tpl) <= 160


def test_live_sms_redis_tracking_tenant_rate_limits_and_failures(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setenv("TWILIO_DRY_RUN", "false")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1234567890abcdef1234567890abcd")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "live_token_abc")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+14155552671")

    with patch("app.services.sms.twilio_service.Client") as mock_client:
        service = TwilioSMSService()
        service.client = mock_client.return_value
    service.redis = fake_redis

    service.client.messages.create.return_value = SimpleNamespace(
        sid="SM99887766", status="queued"
    )
    res = service.send_sms(
        to_number="+919876543210",
        body="Technician assigned",
        tenant_id="tenant-alpha",
        correlation_id="corr-sms-1",
    )
    assert res == SMSResult(
        success=True,
        sid="SM99887766",
        to_number="+919876543210",
        status="queued",
    )
    tracked = service.get_delivery_status("SM99887766")
    assert tracked is not None
    assert tracked["tenant_id"] == "tenant-alpha"
    assert tracked["correlation_id"] == "corr-sms-1"
    assert tracked["status"] == "queued"
    assert fake_redis.ttls["sms_delivery:SM99887766"] == 86400

    # Rate limit isolates per tenant
    for _ in range(4):
        assert (
            service.send_sms(
                to_number="+919876543210",
                body="Ping",
                tenant_id="tenant-alpha",
            ).success
            is True
        )
    limited = service.send_sms(
        to_number="+919876543210",
        body="Over limit",
        tenant_id="tenant-alpha",
    )
    assert limited.success is False
    assert limited.status == "rate_limited"
    assert limited.error_code == "429"

    other_tenant_res = service.send_sms(
        to_number="+919876543210",
        body="Other tenant allowed",
        tenant_id="tenant-beta",
    )
    assert other_tenant_res.success is True

    # Redis outage during send fails open cleanly without crashing send_sms
    broken_redis = MagicMock()
    broken_redis.get.side_effect = RuntimeError("redis down")
    broken_redis.set.side_effect = RuntimeError("redis down")
    service.redis = broken_redis
    res_broken_redis = service.send_sms(to_number="+919876543210", body="Resilient")
    assert res_broken_redis.success is True

    # Permanent 400 error does not retry; transient 503 retries up to 3 times
    service.redis = None
    service.client.messages.create.reset_mock()
    service.client.messages.create.side_effect = TwilioRestException(
        status=400, uri="/Messages", msg="Invalid number"
    )
    perm_fail = service.send_sms(to_number="+919876543210", body="Permanent err")
    assert perm_fail.success is False
    assert perm_fail.status == "failed"
    assert perm_fail.error_code == "400"
    assert service.client.messages.create.call_count == 1

    service.client.messages.create.reset_mock()
    service.client.messages.create.side_effect = [
        TwilioRestException(status=503, uri="/Messages", msg="Unavailable"),
        SimpleNamespace(sid="SM_RECOVERED", status="queued"),
    ]
    with patch("app.services.sms.twilio_service.time.sleep") as mock_sleep:
        recovered = service.send_sms(to_number="+919876543210", body="Retry ok")
    assert recovered.success is True
    assert recovered.sid == "SM_RECOVERED"
    assert service.client.messages.create.call_count == 2
    mock_sleep.assert_called_once_with(1)


def test_send_job_assignment_sms_tenant_isolation_and_router(monkeypatch):
    tech = SimpleNamespace(
        tech_id="tech-sms-1",
        tenant_id="tenant-sms",
        phone_number="+919876543210",
        sms_opt_out=False,
    )
    db = MagicMock()
    added = []
    tech_query = MagicMock()
    tech_filter = MagicMock()
    tech_filter.all.return_value = [tech]
    tech_query.filter.return_value = tech_filter

    def _query(model):
        if model is Technician:
            return tech_query
        return MagicMock()

    def _add(obj):
        if getattr(obj, "id", None) is None:
            obj.id = len(added) + 1
        added.append(obj)

    db.query.side_effect = _query
    db.add.side_effect = _add

    fake_policy = MagicMock()
    fake_policy.evaluate.return_value = SimpleNamespace(
        allowed=True,
        channel="SMS",
        category="STANDARD",
        final_reason_code="ALLOWED",
    )
    monkeypatch.setattr(twilio_sms, "get_redis_client", lambda: _FakeRedis())
    monkeypatch.setattr(
        twilio_sms, "CommunicationConfigurationRepository", MagicMock()
    )
    monkeypatch.setattr(
        twilio_sms, "CommunicationConfigurationService", MagicMock()
    )
    monkeypatch.setattr(twilio_sms, "CustomerProfileRepository", MagicMock())
    monkeypatch.setattr(twilio_sms, "CustomerPreferenceService", MagicMock())
    monkeypatch.setattr(
        twilio_sms,
        "CommunicationDeliveryPolicyService",
        lambda *args, **kwargs: fake_policy,
    )
    monkeypatch.setattr(
        twilio_sms,
        "get_technician_preferences",
        lambda _db, _tid, tenant_id=None: {"sms_enabled": True},
    )
    monkeypatch.setattr(
        twilio_sms, "dispatch_twilio_message", lambda to_phone, body: "SM_ASSIGN_1"
    )

    res = _run_sync(
        twilio_sms.send_job_assignment_sms(
            db=db,
            job_id="job-700",
            job_title="Leak Fix",
            location="Adyar",
            priority="HIGH",
            tech_ids=["tech-sms-1"],
            correlation_id="corr-assign-1",
            effective_message="New job Leak Fix at Adyar",
            tenant_id="tenant-sms",
        )
    )
    assert res["sent"] == 1
    assert res["failed"] == 0
    assert isinstance(added[0], SMSDelivery)
    assert added[0].tenant_id == "tenant-sms"
    assert added[0].status == "sent"
    assert added[0].sms_sid == "SM_ASSIGN_1"

    filter_sql = " ".join(str(arg) for arg in tech_query.filter.call_args[0])
    assert "tenant_id" in filter_sql

    with pytest.raises(ValueError, match="tenant_id"):
        _run_sync(
            twilio_sms.send_job_assignment_sms(
                db=db,
                job_id="job-701",
                job_title="Leak Fix",
                location="Adyar",
                priority="HIGH",
                tech_ids=["tech-sms-1"],
                tenant_id="   ",
            )
        )

    # NotificationRouter._send_sms carries tenant_id=event.tenant_id
    sms_calls = []

    async def _fake_router_sms(*args, **kwargs):
        sms_calls.append(kwargs)
        return {"sent": 1, "failed": 0, "delivery_ids": [1]}

    router = NotificationRouter(
        sms_service=_fake_router_sms,
        email_service=MagicMock(),
        fcm_service=MagicMock(),
    )
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        router,
        "_generate_safe_communication",
        AsyncMock(
            return_value=SimpleNamespace(
                decision=SimpleNamespace(
                    output=SimpleNamespace(text="FieldOps SMS update")
                )
            )
        ),
    )
    event = JobStatusEvent(
        job_id="job-702",
        tenant_id="tenant-router-sms",
        from_status="created",
        to_status="assigned",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="Leak Fix",
        job_location="Adyar",
        technician_id="tech-sms-1",
        technician_name="Karthik",
        customer_id="cust-1",
        customer_name="Meera",
        customer_phone="+919876543210",
        customer_email="meera@example.com",
        eta="10 mins",
        notification_channels=["sms"],
    )
    assert _run_sync(
        router._send_sms(event, "technician", {}, "technician_job_assigned")
    ) is True
    assert sms_calls[0]["tenant_id"] == "tenant-router-sms"


def test_twilio_verification_routes_and_send_sms_route_contract(monkeypatch):
    monkeypatch.setenv("TWILIO_DRY_RUN", "true")
    monkeypatch.setenv("TWILIO_TEST_MODE", "false")
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+14155552671")

    assert get_twilio_sms_verification_status_endpoint(authorization="Bearer tok") == {
        "status": "VERIFIED",
        "provider": "Twilio",
        "channel": "sms",
    }
    cfg = get_twilio_sms_verification_config_endpoint(authorization="Bearer tok")
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "Twilio"
    assert "+14155552671" not in json.dumps(cfg)

    verified = post_verify_twilio_sms_integration_endpoint(
        payload={"phone_number": "9876543210", "body": "FieldOps check"},
        x_tenant_id="tenant-verify",
        authorization="Bearer tok",
    )
    assert verified["status"] == "VERIFIED"
    assert verified["checks"]["phone_validation"]["valid"] is True
    assert verified["checks"]["message_validation"]["valid"] is True
    assert verified["checks"]["preview_check"]["passed"] is True
    assert verified["checks"]["tenant_id"] == "tenant-verify"
    assert "9876543210" not in json.dumps(verified)

    failed = post_verify_twilio_sms_integration_endpoint(
        payload={"phone_number": "bad-phone", "body": "x" * 170},
        x_tenant_id="tenant-verify",
        authorization="Bearer tok",
    )
    assert failed["status"] == "FAILED"
    assert failed["checks"]["phone_validation"]["valid"] is False
    assert failed["checks"]["message_validation"]["valid"] is False

    # Verify /notifications/send-sms passes effective_message & tenant_id (not message_body)
    import app.routes.notifications as notif_routes

    captured = {}

    async def _fake_send_sms(**kwargs):
        captured.update(kwargs)
        return {"sent": 1, "failed": 0, "delivery_ids": [1]}

    monkeypatch.setattr(notif_routes, "send_job_assignment_sms", _fake_send_sms)
    monkeypatch.setattr(
        notif_routes,
        "_load_tenant_job",
        lambda db, job_id, tenant_id: SimpleNamespace(
            id=job_id, service_type="Plumbing", location="OMR", priority="HIGH"
        ),
    )
    monkeypatch.setattr(
        notif_routes,
        "_validate_tenant_technicians",
        lambda db, tech_ids, tenant_id: list(tech_ids),
    )
    monkeypatch.setattr(
        notif_routes,
        "_generate_safe_technician_content",
        AsyncMock(
            return_value=SimpleNamespace(
                decision=SimpleNamespace(title="SMS Job", message="Assigned at OMR")
            )
        ),
    )
    req = SimpleNamespace(headers={"X-Correlation-ID": "corr-sms-route"})
    payload = SimpleNamespace(job_id="job-888", tech_ids=["tech-1"])
    route_res = _run_sync(
        send_sms_notification(
            payload=payload,
            request=req,
            x_tenant_id="tenant-route-sms",
            authorization="Bearer tok",
            db=MagicMock(),
            communication=MagicMock(),
        )
    )
    assert route_res["sent"] == 1
    assert captured["effective_message"] == "Assigned at OMR"
    assert captured["tenant_id"] == "tenant-route-sms"
    assert "message_body" not in captured
