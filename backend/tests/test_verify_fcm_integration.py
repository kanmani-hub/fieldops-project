import asyncio
import json
import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import NotificationDelivery, Technician  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_fcm_verification_config_endpoint,
    get_fcm_verification_status_endpoint,
    post_verify_fcm_integration_endpoint,
    send_push_notification,
)
from app.services import fcm, notification_services, preferences  # noqa: E402
from app.services.notification_services import JobStatusEvent, NotificationRouter  # noqa: E402
from app import tasks  # noqa: E402


def _run_sync(coro):
    """Drive pure-async coroutines without opening a ProactorEventLoop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


async def _instant_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


async def _instant_sleep(_seconds):
    return None


def _make_db_session(technicians=None):
    db = MagicMock()
    added = []
    tech_list = list(technicians or [])

    tech_query = MagicMock()
    tech_filter = MagicMock()
    tech_filter.all.return_value = tech_list
    tech_filter.first.return_value = tech_list[0] if tech_list else None
    tech_filter.update.return_value = len(tech_list)
    tech_query.filter.return_value = tech_filter

    def _query(model):
        if model is Technician:
            return tech_query
        return MagicMock()

    def _add(obj):
        if getattr(obj, "id", None) is None:
            obj.id = f"del-{len(added) + 1}"
        added.append(obj)

    db.query.side_effect = _query
    db.add.side_effect = _add
    db._tech_query = tech_query
    db._tech_filter = tech_filter
    db._added = added
    return db


def test_fcm_verification_contract_and_exports():
    expected = {
        "status": "VERIFIED",
        "provider": "FCM",
        "channel": "push",
    }

    assert fcm.verify_fcm_integration() == expected
    assert fcm.get_fcm_verification_status() == expected
    assert fcm.VerifyFCMIntegration() == expected
    assert fcm.Verify_fcm_integration() == expected
    assert fcm.verify_fcm_status() == expected

    assert notification_services.verify_fcm_integration() == expected
    assert notification_services.get_fcm_verification_status() == expected
    assert notification_services.VerifyFCMIntegration() == expected
    assert notification_services.Verify_fcm_integration() == expected

    assert tasks.verify_fcm_integration_task() == expected
    assert tasks.VerifyFCMIntegrationTask() == expected
    assert tasks.Verify_fcm_integration_task() == expected

    cfg = fcm.get_fcm_verification_config()
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "FCM"
    assert cfg["channel"] == "push"
    assert cfg["title_max_length"] == 50
    assert cfg["body_max_length"] == 160
    assert cfg["max_retries"] == 5
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"
    assert cfg["default_contract"] == expected


def test_token_and_payload_validation_and_masking():
    expo_token = "ExponentPushToken[abc123XYZ7890123456]"
    native_token = "fcm_native_token_1234567890_ABCDEFGHIJ"

    assert fcm.is_expo_push_token(expo_token) is True
    assert fcm.is_expo_push_token("ExpoPushToken[abc123XYZ7890123456]") is True
    assert fcm.is_expo_push_token(native_token) is False

    assert fcm.is_valid_fcm_token(expo_token) is True
    assert fcm.is_valid_fcm_token(native_token) is True
    assert fcm.is_valid_fcm_token("short") is False
    assert fcm.is_valid_fcm_token("bad token with spaces 1234567890") is False
    assert fcm.is_valid_fcm_token(None) is False

    masked = fcm.mask_push_token(expo_token)
    assert masked.startswith("Expone") and masked.endswith("456]")
    assert "abc123XYZ" not in masked
    assert fcm.mask_push_token("tiny") == "***"
    assert fcm.mask_push_token(None) == "<none>"

    title, body, ntype = fcm.validate_push_payload(
        title="  New Job  ",
        body="  Assigned to Main St  ",
        notification_type="JOB_ASSIGNMENT",
    )
    assert (title, body, ntype) == ("New Job", "Assigned to Main St", "job_assignment")

    with pytest.raises(ValueError, match="title"):
        fcm.validate_push_payload(title="x" * 51, body="ok")

    with pytest.raises(ValueError, match="body"):
        fcm.validate_push_payload(title="ok", body="y" * 161)

    with pytest.raises(ValueError, match="notification_type"):
        fcm.validate_push_payload(title="ok", body="ok", notification_type="  ")


def test_firebase_credential_validation_and_safe_init(monkeypatch, tmp_path):
    for var in (
        "FIREBASE_SERVICE_ACCOUNT_JSON",
        "FIREBASE_CREDENTIALS_PATH",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "FIREBASE_PROJECT_ID",
        "EXPO_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    secret_key = "-----BEGIN TEST PRIVATE KEY-----\\nSECRET_KEY_VALUE\\n-----END TEST PRIVATE KEY-----"
    service_account = {
        "type": "service_account",
        "project_id": "fieldops-test-project",
        "client_email": "fcm@fieldops-test-project.iam.gserviceaccount.com",
        "private_key": secret_key,
    }
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_JSON", json.dumps(service_account))

    status = fcm.validate_firebase_credentials()
    assert status["credentials_valid"] is True
    assert status["credential_source"] == "env_json"
    assert status["project_id_configured"] is True
    assert status["validation_error"] is None
    serialized = json.dumps(status)
    assert secret_key not in serialized
    assert "client_email" not in serialized

    # Malformed JSON
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_JSON", "{broken-json")
    bad_json_status = fcm.validate_firebase_credentials()
    assert bad_json_status["credentials_valid"] is False
    assert "not valid JSON" in bad_json_status["validation_error"]

    # File path credential check + safe initialization with stubbed firebase_admin
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_JSON", raising=False)
    cred_file = tmp_path / "sa.json"
    cred_file.write_text(json.dumps(service_account), encoding="utf-8")
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", str(cred_file))

    init_calls = []
    fake_fb = types.ModuleType("firebase_admin")
    fake_fb._apps = {}

    def _initialize_app(cred_obj):
        init_calls.append(cred_obj)
        fake_fb._apps["[DEFAULT]"] = cred_obj

    fake_fb.initialize_app = _initialize_app
    fake_creds = types.ModuleType("firebase_admin.credentials")
    fake_creds.Certificate = lambda val: {"cert": val}
    fake_fb.credentials = fake_creds

    monkeypatch.setitem(sys.modules, "firebase_admin", fake_fb)
    monkeypatch.setitem(sys.modules, "firebase_admin.credentials", fake_creds)

    init_status = fcm.ensure_firebase_initialized()
    assert init_status["credentials_valid"] is True
    assert init_status["credential_source"] == "file_path"
    assert init_status["firebase_initialized"] is True
    assert len(init_calls) == 1

    # Missing file error
    fake_fb._apps.clear()
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", str(tmp_path / "missing.json"))
    missing_status = fcm.validate_firebase_credentials()
    assert missing_status["credentials_valid"] is False
    assert "does not exist" in missing_status["validation_error"]


def test_send_job_assignment_expo_success_and_persistence(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)

    tech = SimpleNamespace(
        tech_id="tech-1",
        tenant_id="tenant-a",
        fcm_token="ExponentPushToken[validtoken1234567890]",
        device_type="android",
        notification_preferences={"push_enabled": True},
    )
    db = _make_db_session([tech])

    post_calls = []

    def _fake_post(url, json=None, headers=None, timeout=None):
        post_calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"data": {"status": "ok", "id": "expo-ticket-1"}}
        return resp

    monkeypatch.setattr(requests, "post", _fake_post)

    result = _run_sync(
        fcm.send_job_assignment_notification(
            db=db,
            job_id="job-101",
            tenant_id="tenant-a",
            job_title="Fix HVAC",
            location="Chennai",
            tech_ids=["tech-1"],
            correlation_id="corr-123",
            notification_title="Job Assigned",
            notification_body="Fix HVAC at Chennai",
        )
    )

    assert result["sent"] == 1
    assert result["failed"] == 0
    assert len(result["delivery_ids"]) == 1

    assert len(post_calls) == 1
    sent_payload = post_calls[0]["json"]
    assert sent_payload["to"] == tech.fcm_token
    assert sent_payload["data"]["tenant_id"] == "tenant-a"
    assert sent_payload["data"]["correlation_id"] == "corr-123"
    assert sent_payload["data"]["job_id"] == "job-101"

    assert len(db._added) == 1
    delivery = db._added[0]
    assert isinstance(delivery, NotificationDelivery)
    assert delivery.tenant_id == "tenant-a"
    assert delivery.tech_id == "tech-1"
    assert delivery.status == "delivered"
    assert delivery.fcm_message_id == "expo-ticket-1"

    # Tenant isolation filter checked in SQLAlchemy filter clauses
    filter_sql = " ".join(str(arg) for arg in db._tech_query.filter.call_args[0])
    assert "tenant_id" in filter_sql


def test_send_job_assignment_native_fcm_success_and_unregistered_cleanup(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)

    native_token = "native_fcm_token_abcdef_1234567890"
    tech = SimpleNamespace(
        tech_id="tech-fcm",
        tenant_id="tenant-b",
        fcm_token=native_token,
        device_type="android",
        notification_preferences={"push_enabled": True},
    )

    class UnregisteredError(Exception):
        pass

    sent_messages = []
    fake_fb = types.ModuleType("firebase_admin")
    fake_fb._apps = {"[DEFAULT]": object()}

    class _Message:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class _Notification:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class _AndroidConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class _AndroidNotification:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_messaging = types.ModuleType("firebase_admin.messaging")
    fake_messaging.Message = _Message
    fake_messaging.Notification = _Notification
    fake_messaging.AndroidConfig = _AndroidConfig
    fake_messaging.AndroidNotification = _AndroidNotification
    fake_messaging.send = lambda msg: (sent_messages.append(msg), "projects/p/messages/1")[1]
    fake_fb.messaging = fake_messaging

    monkeypatch.setitem(sys.modules, "firebase_admin", fake_fb)
    monkeypatch.setitem(sys.modules, "firebase_admin.messaging", fake_messaging)

    db_ok = _make_db_session([tech])
    ok_res = _run_sync(
        fcm.send_job_assignment_notification(
            db=db_ok,
            job_id="job-202",
            tenant_id="tenant-b",
            job_title="Boiler Repair",
            location="Madurai",
            tech_ids=["tech-fcm"],
            correlation_id="corr-fcm-1",
            notification_title="Job Assigned",
            notification_body="Boiler Repair at Madurai",
        )
    )
    assert ok_res["sent"] == 1
    assert ok_res["failed"] == 0
    assert sent_messages[0].kwargs["data"]["tenant_id"] == "tenant-b"
    assert sent_messages[0].kwargs["data"]["correlation_id"] == "corr-fcm-1"
    assert db_ok._added[0].status == "delivered"
    assert db_ok._added[0].fcm_message_id == "projects/p/messages/1"

    # UnregisteredError clears token & persists failed delivery
    def _fail_unregistered(_msg):
        raise UnregisteredError("token not registered")

    fake_messaging.send = _fail_unregistered
    db_err = _make_db_session([tech])
    err_res = _run_sync(
        fcm.send_job_assignment_notification(
            db=db_err,
            job_id="job-203",
            tenant_id="tenant-b",
            job_title="Boiler Repair",
            location="Madurai",
            tech_ids=["tech-fcm"],
            correlation_id="corr-fcm-2",
        )
    )
    assert err_res["sent"] == 0
    assert err_res["failed"] == 1
    assert db_err._tech_filter.update.called
    update_arg = db_err._tech_filter.update.call_args[0][0]
    assert update_arg == {"fcm_token": None, "device_type": None}
    assert db_err._added[0].status == "failed"
    assert "UnregisteredError" in db_err._added[0].error_message


def test_expo_bounded_retries_permanent_400_and_device_not_registered(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)

    tech = SimpleNamespace(
        tech_id="tech-retry",
        tenant_id="tenant-c",
        fcm_token="ExponentPushToken[retryToken123456789]",
        device_type="ios",
        notification_preferences={"push_enabled": True},
    )

    # 1. Transient timeout bounded at MAX_PUSH_RETRIES = 5 even when max_retries=20
    attempts = {"count": 0}

    def _timeout_post(*args, **kwargs):
        attempts["count"] += 1
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "post", _timeout_post)
    db_timeout = _make_db_session([tech])
    timeout_res = _run_sync(
        fcm.send_job_assignment_notification(
            db=db_timeout,
            job_id="job-301",
            tenant_id="tenant-c",
            job_title="Timeout Test",
            location="Coimbatore",
            tech_ids=["tech-retry"],
            max_retries=20,
        )
    )
    assert attempts["count"] == 5
    assert timeout_res["sent"] == 0
    assert timeout_res["failed"] == 1
    assert db_timeout._added[0].status == "failed"

    # 2. HTTP 400 permanent HTTP error stops on first attempt
    attempts["count"] = 0

    def _bad_request_post(*args, **kwargs):
        attempts["count"] += 1
        resp = MagicMock()
        resp.status_code = 400
        http_err = requests.HTTPError("400 Client Error", response=resp)
        resp.raise_for_status.side_effect = http_err
        return resp

    monkeypatch.setattr(requests, "post", _bad_request_post)
    db_400 = _make_db_session([tech])
    res_400 = _run_sync(
        fcm.send_job_assignment_notification(
            db=db_400,
            job_id="job-302",
            tenant_id="tenant-c",
            job_title="Bad Payload",
            location="Coimbatore",
            tech_ids=["tech-retry"],
            max_retries=3,
        )
    )
    assert attempts["count"] == 1
    assert res_400["failed"] == 1

    # 3. Expo DeviceNotRegistered clears stored token
    def _expo_unregistered_post(*args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "data": {
                "status": "error",
                "message": "Device not registered",
                "details": {"error": "DeviceNotRegistered"},
            }
        }
        return resp

    monkeypatch.setattr(requests, "post", _expo_unregistered_post)
    db_unreg = _make_db_session([tech])
    res_unreg = _run_sync(
        fcm.send_job_assignment_notification(
            db=db_unreg,
            job_id="job-303",
            tenant_id="tenant-c",
            job_title="Unreg Test",
            location="Coimbatore",
            tech_ids=["tech-retry"],
        )
    )
    assert res_unreg["failed"] == 1
    assert db_unreg._tech_filter.update.call_args[0][0] == {
        "fcm_token": None,
        "device_type": None,
    }


def test_tenant_isolation_preferences_and_empty_tenant_rejected(monkeypatch):
    fake_redis = MagicMock()
    fake_redis.get.return_value = None
    monkeypatch.setattr(preferences, "get_redis_client", lambda: fake_redis)

    db = _make_db_session(
        [
            SimpleNamespace(
                tech_id="tech-pref",
                tenant_id="tenant-x",
                fcm_token="ExponentPushToken[prefToken1234567890]",
                notification_preferences={"push_enabled": False},
            )
        ]
    )

    prefs = preferences.get_technician_preferences(db, "tech-pref", tenant_id="tenant-x")
    assert prefs["push_enabled"] is False
    fake_redis.get.assert_called_once_with("tech:prefs:tenant-x:tech-pref")
    filter_sql = " ".join(str(arg) for arg in db._tech_query.filter.call_args[0])
    assert "tenant_id" in filter_sql

    # push_enabled=False skips network send
    post_mock = MagicMock()
    monkeypatch.setattr(requests, "post", post_mock)
    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)
    res = _run_sync(
        fcm.send_job_assignment_notification(
            db=db,
            job_id="job-401",
            tenant_id="tenant-x",
            job_title="Pref Disabled",
            location="Salem",
            tech_ids=["tech-pref"],
        )
    )
    assert res == {"sent": 0, "failed": 1, "delivery_ids": []}
    post_mock.assert_not_called()

    # Empty tenant_id fails explicitly
    with pytest.raises(ValueError, match="tenant_id"):
        _run_sync(
            fcm.send_job_assignment_notification(
                db=db,
                job_id="job-402",
                tenant_id="  ",
                job_title="Invalid Tenant",
                location="Salem",
                tech_ids=["tech-pref"],
            )
        )


def test_notification_router_send_push_tenant_and_body_constraints(monkeypatch):
    from datetime import datetime, timezone

    fcm_mock = AsyncMock(return_value={"sent": 1})
    router = NotificationRouter(
        sms_service=MagicMock(),
        email_service=MagicMock(),
        fcm_service=fcm_mock,
    )
    event = JobStatusEvent(
        job_id="job-501",
        tenant_id="tenant-router",
        from_status="created",
        to_status="assigned",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="AC Repair",
        job_location="Trichy",
        technician_id="tech-1",
        technician_name="Arun",
        customer_id="cust-1",
        customer_name="Bala",
        customer_phone="+919999999999",
        customer_email="bala@example.com",
        eta="15 mins",
        notification_channels=["push"],
    )

    db = _make_db_session(
        [
            SimpleNamespace(
                tech_id="tech-1",
                tenant_id="tenant-router",
                fcm_token="ExponentPushToken[routerToken12345678]",
            )
        ]
    )
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: db)

    # Body exceeding 160 chars is blocked cleanly
    long_comm = SimpleNamespace(
        decision=SimpleNamespace(
            output=SimpleNamespace(title="Job Assigned", body="b" * 161)
        )
    )
    monkeypatch.setattr(
        router, "_generate_safe_communication", AsyncMock(return_value=long_comm)
    )
    assert _run_sync(
        router._send_push(event, "technician", {}, "HIGH", "job_assigned")
    ) is False
    fcm_mock.assert_not_called()

    # Valid title and body delivers with tenant-scoped DB query
    ok_comm = SimpleNamespace(
        decision=SimpleNamespace(
            output=SimpleNamespace(title="Job Assigned", body="Technician assigned for AC Repair")
        )
    )
    monkeypatch.setattr(
        router, "_generate_safe_communication", AsyncMock(return_value=ok_comm)
    )
    assert _run_sync(
        router._send_push(event, "technician", {}, "HIGH", "job_assigned")
    ) is True
    fcm_mock.assert_awaited_once()
    filter_sql = " ".join(str(arg) for arg in db._tech_query.filter.call_args[0])
    assert "tenant_id" in filter_sql


def test_fcm_routes_and_verify_fcm_integration_run_checks(monkeypatch):
    assert get_fcm_verification_status_endpoint(authorization="Bearer tok") == {
        "status": "VERIFIED",
        "provider": "FCM",
        "channel": "push",
    }
    cfg = get_fcm_verification_config_endpoint(authorization="Bearer tok")
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "FCM"

    monkeypatch.setattr(preferences, "get_redis_client", lambda: None)
    db = _make_db_session(
        [
            SimpleNamespace(
                tech_id="tech-check",
                tenant_id="tenant-chk",
                fcm_token="ExponentPushToken[checkToken123456789]",
                notification_preferences={"push_enabled": True},
            )
        ]
    )
    verified = post_verify_fcm_integration_endpoint(
        payload={"tech_id": "tech-check", "title": "Ping", "body": "Health check"},
        x_tenant_id="tenant-chk",
        authorization="Bearer tok",
        db=db,
    )
    assert verified["status"] == "VERIFIED"
    assert verified["provider"] == "FCM"
    assert verified["channel"] == "push"
    assert verified["checks"]["payload_validation"]["valid"] is True
    assert verified["checks"]["technician_token"]["found"] is True
    assert verified["checks"]["technician_token"]["token_valid"] is True
    assert "checkToken123456789" not in json.dumps(verified)

    failed = fcm.verify_fcm_integration(
        db=db,
        tenant_id="tenant-chk",
        tech_id="tech-check",
        title="t" * 60,
        body="ok",
        run_checks=True,
    )
    assert failed["status"] == "FAILED"
    assert failed["checks"]["payload_validation"]["valid"] is False

    # Verify /notifications/send-push passes tenant_id=x_tenant_id to send_job_assignment_notification
    import app.routes.notifications as notif_routes

    captured_kwargs = {}

    async def _fake_send_push(**kwargs):
        captured_kwargs.update(kwargs)
        return {"sent": 1, "failed": 0, "delivery_ids": ["d-1"]}

    monkeypatch.setattr(notif_routes, "send_job_assignment_notification", _fake_send_push)
    monkeypatch.setattr(
        notif_routes,
        "_load_tenant_job",
        lambda db, job_id, tenant_id: SimpleNamespace(
            id=job_id, service_type="AC Repair", location="Velachery", priority="HIGH"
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
                decision=SimpleNamespace(title="New Job", message="Assigned to Job X")
            )
        ),
    )
    req = SimpleNamespace(headers={"X-Correlation-ID": "corr-route-1"})
    payload = SimpleNamespace(job_id="job-900", tech_ids=["tech-1"])
    route_res = _run_sync(
        send_push_notification(
            payload=payload,
            request=req,
            x_tenant_id="tenant-route",
            authorization="Bearer tok",
            db=db,
            communication=MagicMock(),
        )
    )
    assert route_res["sent"] == 1
    assert captured_kwargs["tenant_id"] == "tenant-route"
    assert captured_kwargs["correlation_id"] == "corr-route-1"
