import asyncio
import json
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import main as app_main  # noqa: E402
from app.models import (  # noqa: E402
    AuditEvent,
    InAppNotification,
    Job,
    NotificationChannelDelivery,
    NotificationDelivery,
    Organization,
    Technician,
)
from app.routes import admin_metrics as admin_metrics_routes  # noqa: E402
from app.routes import alerts as alerts_routes  # noqa: E402
from app.runtime.metrics import runtime_metrics_collector  # noqa: E402
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import integration_alerts as alerts_mod  # noqa: E402
from app.services import integration_metrics as metrics_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.google_maps_client import GoogleMapsClient  # noqa: E402
from app.services.integration_alerts import (  # noqa: E402
    DEFAULT_ALERT_THRESHOLDS,
    DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG,
    INTEGRATION_ALERT_TYPES,
    AddIntegrationFailureAlerts,
    Add_integration_failure_alerts,
    add_integration_failure_alerts,
    evaluate_integration_alert_thresholds,
    get_integration_failure_alerts_status,
    normalize_alert_type,
    reset_integration_alerts,
    trigger_integration_failure_alert,
    validate_alert_thresholds,
)
from app.services.integration_errors import IntegrationError  # noqa: E402
from app.services.integration_metrics import (  # noqa: E402
    record_integration_metric,
    reset_integration_metrics,
)
from app.services.integration_retry import (  # noqa: E402
    IntegrationRetryExecutor,
    IntegrationRetryPolicy,
)
from app.services.notification_services import SendGridEmailService  # noqa: E402
from app.services.sms import twilio_service as twilio_mod  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _DummyRedis:
    def __init__(self):
        self.data = {}
        self.published = []

    def get(self, key):
        return self.data.get(key)

    def set(self, key, val, ex=None):
        self.data[key] = str(val)
        return True

    def setex(self, key, ttl, val):
        self.data[key] = str(val)

    def expire(self, key, ttl):
        return True

    def incr(self, key, amount=1):
        new_val = int(float(self.data.get(key, 0))) + int(amount)
        self.data[key] = str(new_val)
        return new_val

    def publish(self, channel, message):
        self.published.append((channel, json.loads(message)))
        return 1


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
        db.add(Organization(id="tenant-b", name="Tenant Beta", slug="tenant-b"))
        db.commit()
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def _reset_state():
    reset_integration_metrics()
    reset_integration_alerts()
    yield
    reset_integration_metrics()
    reset_integration_alerts()


def test_integration_failure_alerts_canonical_contract_validation_and_reexports():
    expected = {
        "status": "ENABLED",
        "alert_types": ["provider_failure", "quota_pressure", "retry_exhaustion"],
    }
    assert DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG == expected
    assert list(INTEGRATION_ALERT_TYPES) == expected["alert_types"]
    assert get_integration_failure_alerts_status() == expected
    assert add_integration_failure_alerts() == expected
    assert AddIntegrationFailureAlerts() == expected
    assert Add_integration_failure_alerts() == expected

    # Re-exports across integration service boundaries
    assert gmaps_mod.add_integration_failure_alerts() == expected
    assert notif_mod.add_integration_failure_alerts() == expected
    assert fcm_mod.add_integration_failure_alerts() == expected
    assert twilio_mod.add_integration_failure_alerts() == expected

    # Validation checks
    assert normalize_alert_type("quota_pressure") == "quota_pressure"
    with pytest.raises(ValueError):
        normalize_alert_type("")
    with pytest.raises(ValueError):
        normalize_alert_type("invalid_alert_type")
    with pytest.raises(ValueError):
        validate_alert_thresholds({"provider_failure_count": 0})
    with pytest.raises(ValueError):
        validate_alert_thresholds({"timeout_rate": 1.5})
    with pytest.raises(ValueError):
        validate_alert_thresholds({"cooldown_seconds": -5})


def test_actionable_thresholds_evaluate_all_three_alert_types(sqlite_db):
    redis = _DummyRedis()

    # 1. Seed elevated timeout rate (4 calls, 3 timeouts = 0.75 >= 0.5) & failures on twilio.send_sms
    for _ in range(3):
        record_integration_metric(
            redis,
            provider="twilio",
            operation="send_sms",
            calls=1,
            failure=1,
            timeout=1,
            latency_ms=800,
        )
    record_integration_metric(
        redis,
        provider="twilio",
        operation="send_sms",
        calls=1,
        success=1,
        latency_ms=40,
    )

    # 2. Seed Maps quota pressure & retry exhaustion in Redis
    redis.setex("metrics:maps_quota_pressure_active", 300, "1")
    redis.data["metrics:maps_api_rate_limit_failures"] = "5"
    redis.data["metrics:integration_retry_terminal_total:email"] = "2"

    dispatched_callbacks = []
    report = evaluate_integration_alert_thresholds(
        redis_client=redis,
        db=sqlite_db,
        tenant_id="tenant-a",
        entity_id="job-alert-1",
        correlation_id="corr-eval-alerts",
        notify_callback=dispatched_callbacks.append,
    )

    alert_types_fired = {a["alert_type"] for a in report["alerts"]}
    assert alert_types_fired == {"provider_failure", "quota_pressure", "retry_exhaustion"}
    assert report["alerts_dispatched"] == 3
    assert report["alerts_suppressed"] == 0
    assert len(dispatched_callbacks) == 3

    # Verify provider + operation context, InAppNotification, AuditEvent, PubSub, & MetricsCollector
    sms_alert = next(a for a in report["alerts"] if a["alert_type"] == "provider_failure")
    assert sms_alert["provider"] == "twilio"
    assert sms_alert["operation"] == "send_sms"
    assert sms_alert["correlation_id"] == "corr-eval-alerts"
    assert "in_app" in sms_alert["routed_channels"]
    assert "audit_log" in sms_alert["routed_channels"]
    assert "redis_pubsub" in sms_alert["routed_channels"]

    notifs = sqlite_db.query(InAppNotification).filter(InAppNotification.tenant_id == "tenant-a").all()
    assert len(notifs) == 3
    assert all(n.type == "integration_alert" and n.status == "UNREAD" for n in notifs)

    audits = sqlite_db.query(AuditEvent).filter(AuditEvent.event_type == "INTEGRATION_FAILURE_ALERT").all()
    assert len(audits) == 3
    assert len(redis.published) == 3
    assert any(a["alert_type"] == "quota_pressure" for a in runtime_metrics_collector.snapshot()["integration_alerts"])


def test_alert_storm_grouping_and_tenant_isolation(sqlite_db):
    redis = _DummyRedis()
    callbacks = []

    # Repeat same failure 5 times within cooldown window for tenant-a -> only 1 notification sent!
    outcomes = []
    for i in range(5):
        outcomes.append(
            trigger_integration_failure_alert(
                alert_type="provider_failure",
                provider="sendgrid",
                operation="send_email",
                reason=f"Transient outage attempt {i}",
                cooldown_seconds=300,
                db=sqlite_db,
                redis_client=redis,
                tenant_id="tenant-a",
                entity_id="job-grp-1",
                correlation_id=f"corr-grp-{i}",
                notify_callback=callbacks.append,
            )
        )

    assert outcomes[0]["dispatched"] is True
    assert outcomes[0]["suppressed"] is False
    assert outcomes[0]["grouped_count"] == 1
    for idx in range(1, 5):
        assert outcomes[idx]["dispatched"] is False
        assert outcomes[idx]["suppressed"] is True
        assert outcomes[idx]["grouped"] is True
        assert outcomes[idx]["grouped_count"] == idx + 1

    assert len(callbacks) == 1
    assert int(redis.get("metrics:integration_alerts_dispatched:provider_failure")) == 1
    assert int(redis.get("metrics:integration_alerts_suppressed:provider_failure")) == 4

    # Only ONE InAppNotification row exists for tenant-a and its metadata reflects grouped_count=5
    tenant_a_notifs = sqlite_db.query(InAppNotification).filter(InAppNotification.tenant_id == "tenant-a").all()
    assert len(tenant_a_notifs) == 1
    assert tenant_a_notifs[0].notification_metadata["grouped_count"] == 5

    # Different tenant (tenant-b) triggers independently without cross-tenant suppression
    tenant_b_alert = trigger_integration_failure_alert(
        alert_type="provider_failure",
        provider="sendgrid",
        operation="send_email",
        reason="Outage on tenant B",
        cooldown_seconds=300,
        db=sqlite_db,
        redis_client=redis,
        tenant_id="tenant-b",
        correlation_id="corr-tenant-b",
        notify_callback=callbacks.append,
    )
    assert tenant_b_alert["dispatched"] is True
    assert tenant_b_alert["grouped_count"] == 1
    assert len(callbacks) == 2


def test_end_to_end_retry_exhaustion_maps_quota_and_secret_redaction(sqlite_db, monkeypatch, caplog):
    redis = _DummyRedis()
    secret_key = "AIzaAlertSecretKey999"
    secret_token = "twilio_alert_secret_tok_999"

    # 1. IntegrationRetryExecutor exhausts retries -> routes retry_exhaustion alert & scrubs secrets
    executor = IntegrationRetryExecutor(
        IntegrationRetryPolicy("sms", max_attempts=2),
        db=sqlite_db,
        redis_client=redis,
        sleep_fn=lambda _d: None,
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(IntegrationError):
            executor.execute_sync(
                lambda: (_ for _ in ()).throw(
                    TimeoutError(f"Gateway timeout ?key={secret_key} Bearer {secret_token}")
                ),
                provider="twilio",
                operation="send_sms",
                tenant_id="tenant-a",
                entity_id="job-e2e-1",
                correlation_id="corr-e2e-retry-alert",
            )

    retry_alerts = [a for a in runtime_metrics_collector.snapshot()["integration_alerts"] if a["alert_type"] == "retry_exhaustion"]
    assert len(retry_alerts) >= 1
    assert retry_alerts[-1]["provider"] == "twilio"
    assert retry_alerts[-1]["operation"] == "send_sms"
    assert retry_alerts[-1]["correlation_id"] == "corr-e2e-retry-alert"

    audit = sqlite_db.query(AuditEvent).filter(AuditEvent.event_type == "INTEGRATION_FAILURE_ALERT").first()
    assert audit is not None
    assert secret_key not in (audit.reason or "")
    assert secret_token not in (audit.reason or "")
    assert secret_key not in caplog.text
    assert secret_token not in caplog.text

    # 2. Google Maps sustained 429 rate-limit triggers quota_pressure operational alert
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD", "2")
    gmaps = GoogleMapsClient(redis_client=redis, tenant_id="tenant-a", entity_id="job-gm-alert")
    gmaps._record_metric_failure("rate_limit_429", operation="distance_matrix", is_rate_limit=True, correlation_id="corr-gm-q1")
    gmaps._record_metric_failure("rate_limit_429", operation="distance_matrix", is_rate_limit=True, correlation_id="corr-gm-q2")

    assert int(redis.get("metrics:integration_alerts_dispatched:quota_pressure")) == 1

    # 3. SendGrid exhausted timeout triggers retry_exhaustion alert safely
    fake_sg = MagicMock()
    fake_sg.send.side_effect = TimeoutError(f"SendGrid timeout ?key={secret_key}")
    sg_svc = SendGridEmailService(
        api_key="SG.AlertTestKey123.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=fake_sg,
        max_retries=2,
    )

    async def _fast_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _fast_sleep(_d):
        return None

    monkeypatch.setattr(notif_mod.asyncio, "to_thread", _fast_to_thread)
    monkeypatch.setattr(notif_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(notif_mod, "get_redis_client", lambda: redis)

    sg_res = _run_sync(
        sg_svc.send_email(
            "cust@example.com",
            "Update",
            "<p>Test</p>",
            tenant_id="tenant-a",
            correlation_id="corr-sg-alert",
            job_id="999",
        )
    )
    assert sg_res.success is False
    assert any(
        ev.get("provider") == "sendgrid" and ev.get("alert_type") == "retry_exhaustion"
        for _, ev in redis.published
    )


def test_monitoring_and_alert_routes_and_tenant_authorization(sqlite_db):
    redis = _DummyRedis()
    registered_paths = {getattr(r, "path", None) for r in app_main.app.routes}
    assert "/admin/metrics/integrations/alerts/status" in registered_paths
    assert "/admin/metrics/integrations/alerts/config" in registered_paths
    assert "/admin/metrics/integrations/alerts/evaluate" in registered_paths
    assert "/alerts/integrations/status" in registered_paths
    assert "/alerts/integrations/config" in registered_paths
    assert "/alerts/integrations/evaluate" in registered_paths

    user_a = SimpleNamespace(tenant_id="tenant-a", is_super_admin=False)
    assert admin_metrics_routes.get_integration_alerts_status_route(current_user=user_a) == DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG
    assert alerts_routes.get_alerts_integration_status_route(current_user=user_a) == DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG

    cfg = admin_metrics_routes.get_integration_alerts_config_route(
        correlation_id="corr-al-cfg",
        x_tenant_id="tenant-a",
        current_user=user_a,
    )
    assert cfg["thresholds"] == DEFAULT_ALERT_THRESHOLDS
    assert cfg["tenant_id"] == "tenant-a"
    assert cfg["correlation_id"] == "corr-al-cfg"

    for _ in range(3):
        record_integration_metric(
            redis,
            provider="twilio",
            operation="send_sms",
            calls=1,
            failure=1,
            latency_ms=100,
        )

    eval_res = alerts_routes.post_alerts_integration_evaluate_route(
        provider="twilio",
        operation="send_sms",
        correlation_id="corr-al-route",
        x_tenant_id="tenant-a",
        db=sqlite_db,
        current_user=user_a,
        redis_client=redis,
    )
    assert eval_res["alerts_dispatched"] == 1
    assert eval_res["correlation_id"] == "corr-al-route"

    # Cross-tenant access denied with HTTP 403
    with pytest.raises(HTTPException) as exc_403_admin:
        admin_metrics_routes.evaluate_integration_alerts_route(
            provider=None,
            operation=None,
            correlation_id="corr-forged",
            x_tenant_id="tenant-b",
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_403_admin.value.status_code == 403

    with pytest.raises(HTTPException) as exc_403_alerts:
        alerts_routes.post_alerts_integration_evaluate_route(
            provider=None,
            operation=None,
            correlation_id="corr-forged",
            x_tenant_id="tenant-b",
            db=sqlite_db,
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_403_alerts.value.status_code == 403
