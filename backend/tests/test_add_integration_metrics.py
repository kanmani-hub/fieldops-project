import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import HTTPException
import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import main as app_main  # noqa: E402
from app import redis_client as redis_mod  # noqa: E402
from app.redis_client import RedisCacheManager  # noqa: E402
from app.routes import admin_metrics as admin_metrics_routes  # noqa: E402
from app.runtime.metrics import runtime_metrics_collector  # noqa: E402
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import integration_metrics as metrics_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.google_maps_client import GoogleMapsClient  # noqa: E402
from app.services.integration_errors import IntegrationError  # noqa: E402
from app.services.integration_metrics import (  # noqa: E402
    DEFAULT_INTEGRATION_METRICS_CONFIG,
    INTEGRATION_METRIC_DIMENSIONS,
    STABLE_INTEGRATION_METRIC_NAMES,
    AddIntegrationMetrics,
    Add_integration_metrics,
    add_integration_metrics,
    format_integration_metrics_prometheus,
    get_integration_metrics_report,
    get_integration_metrics_status,
    normalize_metric_operation,
    normalize_metric_provider,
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

    def incrbyfloat(self, key, amount):
        new_val = float(self.data.get(key, 0.0)) + float(amount)
        self.data[key] = str(new_val)
        return new_val


class _FailingRedis:
    def get(self, key):
        raise ConnectionError("Redis unavailable")

    def set(self, key, val, ex=None):
        raise ConnectionError("Redis unavailable")

    def setex(self, key, ttl, val):
        raise ConnectionError("Redis unavailable")

    def incr(self, key, amount=1):
        raise ConnectionError("Redis unavailable")


@pytest.fixture(autouse=True)
def _clean_metrics():
    reset_integration_metrics()
    yield
    reset_integration_metrics()


def test_integration_metrics_canonical_contract_stable_names_and_reexports():
    expected = {
        "status": "ENABLED",
        "metrics": ["calls", "success", "failure", "latency", "retry", "timeout", "fallback"],
    }
    assert DEFAULT_INTEGRATION_METRICS_CONFIG == expected
    assert list(INTEGRATION_METRIC_DIMENSIONS) == expected["metrics"]
    assert get_integration_metrics_status() == expected
    assert add_integration_metrics() == expected
    assert AddIntegrationMetrics() == expected
    assert Add_integration_metrics() == expected

    # Re-exported cleanly from maps, notifications, redis_client, twilio, and fcm
    assert gmaps_mod.add_integration_metrics() == expected
    assert notif_mod.add_integration_metrics() == expected
    assert redis_mod.add_integration_metrics() == expected
    assert twilio_mod.add_integration_metrics() == expected
    assert fcm_mod.add_integration_metrics() == expected

    assert STABLE_INTEGRATION_METRIC_NAMES == {
        "calls": "fieldops_integration_calls_total",
        "success": "fieldops_integration_success_total",
        "failure": "fieldops_integration_failure_total",
        "latency": "fieldops_integration_latency_ms",
        "retry": "fieldops_integration_retry_total",
        "timeout": "fieldops_integration_timeout_total",
        "fallback": "fieldops_integration_fallback_total",
    }

    detailed = add_integration_metrics(
        tenant_id="tenant-a",
        entity_id="job-m-1",
        correlation_id="corr-metrics-cfg",
        run_checks=True,
    )
    assert detailed["status"] == "ENABLED"
    assert detailed["tenant_id"] == "tenant-a"
    assert detailed["entity_id"] == "job-m-1"
    assert detailed["correlation_id"] == "corr-metrics-cfg"
    assert detailed["config"]["high_cardinality_pii_excluded"] is True


def test_dimension_normalization_blocks_high_cardinality_pii_and_secrets():
    assert normalize_metric_provider("Google Maps") == "google_maps"
    assert normalize_metric_provider("twilio") == "twilio"
    assert normalize_metric_provider("sendgrid") == "sendgrid"
    assert normalize_metric_provider("alice@example.com") == "other"
    assert normalize_metric_provider("+919876543210") == "other"
    assert normalize_metric_provider("AIzaSecretKey123") == "other"

    assert normalize_metric_operation("distance") == "distance"
    assert normalize_metric_operation("send_email") == "send_email"
    assert normalize_metric_operation("12.9716,77.5946") == "other"
    assert normalize_metric_operation("user@secret.io") == "other"

    redis = _DummyRedis()
    record_integration_metric(
        redis,
        provider="alice@example.com",
        operation="12.9716,77.5946",
        calls=1,
        failure=1,
        latency_ms=15,
    )
    report = get_integration_metrics_report(redis, tenant_id="tenant-a", correlation_id="corr-pii-dim")
    prom = format_integration_metrics_prometheus(report)
    serialized = json.dumps(report) + "\n" + prom + "\n" + json.dumps(redis.data)
    assert "alice@example.com" not in serialized
    assert "12.9716,77.5946" not in serialized
    assert "other.other" in report["dimensions"]


def test_google_maps_and_sendgrid_record_calls_latency_retry_timeout_and_fallback(monkeypatch):
    redis = _DummyRedis()
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaMetricsTestKey12345")

    # 1. Google Maps timeout -> records call, failure, timeout AND Haversine fallback
    gmaps = GoogleMapsClient(redis_client=redis, tenant_id="tenant-a", entity_id="job-gm-m")

    class _TimeoutCtx:
        async def __aenter__(self):
            raise asyncio.TimeoutError("Maps timed out")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _TimeoutSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            return _TimeoutCtx()

    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", _TimeoutSession)
    fb_res = _run_sync(
        gmaps.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            tenant_id="tenant-a",
            correlation_id="corr-gm-m-1",
        )
    )
    assert fb_res["fallback_used"] is True

    gm_report = get_integration_metrics_report(redis, provider="google_maps", operation="distance")
    gm_dim = gm_report["dimensions"]["google_maps.distance"]
    assert gm_dim["calls"] == 1
    assert gm_dim["failure"] == 1
    assert gm_dim["timeout"] == 1
    assert gm_dim["fallback"] == 1

    # 2. SendGrid transient 503 then 202 recovery -> records 2 calls, 1 retry, 1 success, latency
    fake_sg = MagicMock()
    fake_sg.send.side_effect = [
        SimpleNamespace(status_code=503, headers={}),
        SimpleNamespace(status_code=202, headers={"x-message-id": "sg-ok-metrics"}),
    ]
    sg_svc = SendGridEmailService(
        api_key="SG.MetricsSecretKey123.abcdef",
        from_email="noreply@fieldops.io",
        test_mode=False,
        client=fake_sg,
        max_retries=3,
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
            "Status Update",
            "<p>Arriving</p>",
            tenant_id="tenant-a",
            correlation_id="corr-sg-m-1",
        )
    )
    assert sg_res.success is True

    sg_report = get_integration_metrics_report(redis, provider="sendgrid", operation="send_email")
    sg_dim = sg_report["dimensions"]["sendgrid.send_email"]
    assert sg_dim["calls"] == 2
    assert sg_dim["retry"] == 1
    assert sg_dim["success"] == 1
    assert sg_dim["failure"] == 0
    assert sg_dim["latency"]["count"] >= 2


def test_metrics_continue_to_work_when_provider_and_redis_are_unavailable():
    # Both external provider AND Redis fail -> in-memory collector still captures exact metrics
    failing_redis = _FailingRedis()
    executor = IntegrationRetryExecutor(
        IntegrationRetryPolicy("sms", max_attempts=3),
        redis_client=failing_redis,
        sleep_fn=lambda _d: None,
    )

    with pytest.raises(IntegrationError):
        executor.execute_sync(
            lambda: (_ for _ in ()).throw(TimeoutError("Twilio completely unreachable")),
            provider="twilio",
            operation="send_sms",
            tenant_id="tenant-a",
            correlation_id="corr-redis-down",
        )

    # Metrics remain accessible even with None or broken Redis
    report_none = get_integration_metrics_report(None, provider="twilio", operation="send_sms")
    tw_dim = report_none["dimensions"]["twilio.send_sms"]
    assert tw_dim["calls"] == 3
    assert tw_dim["retry"] == 2
    assert tw_dim["failure"] == 1
    assert tw_dim["timeout"] == 3
    assert tw_dim["latency"]["count"] == 3

    # Google Maps distance fallback with NO Redis still records metrics cleanly
    gmaps_no_redis = GoogleMapsClient(redis_client=None, tenant_id="tenant-a")
    no_redis_res = _run_sync(
        gmaps_no_redis.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            tenant_id="tenant-a",
            correlation_id="corr-no-redis-gm",
        )
    )
    assert no_redis_res["fallback_used"] is True
    gm_report = get_integration_metrics_report(None, provider="google_maps", operation="distance")
    assert gm_report["dimensions"]["google_maps.distance"]["fallback"] == 1


def test_monitoring_collector_redis_manager_routes_and_tenant_isolation():
    redis = _DummyRedis()
    record_integration_metric(
        redis,
        provider="expo",
        operation="send_push",
        calls=2,
        success=1,
        failure=1,
        retry=1,
        latency_ms=40,
    )

    # 1. Runtime MetricsCollector includes live integration_metrics snapshot
    snap = runtime_metrics_collector.snapshot()
    assert "integration_metrics" in snap
    assert snap["integration_metrics"]["totals"]["calls"] >= 2
    assert "expo.send_push" in snap["integration_metrics"]["dimensions"]

    # 2. RedisCacheManager.get_integration_metrics exposes metrics safely (without connecting live Redis socket)
    cache_mgr = object.__new__(RedisCacheManager)
    cache_mgr._degraded_mode = True
    cache_mgr._execute_with_retry = lambda *a, **kw: None
    cache_mgr.client = _FailingRedis()
    mgr_report = cache_mgr.get_integration_metrics(tenant_id="tenant-a", correlation_id="corr-mgr-1")
    assert mgr_report["status"] == "ENABLED"
    assert mgr_report["redis_degraded_mode"] is True
    assert mgr_report["totals"]["calls"] >= 2

    # 3. Admin metrics HTTP routes registered and tenant-isolated
    registered_paths = {getattr(r, "path", None) for r in app_main.app.routes}
    assert "/admin/metrics/integrations/status" in registered_paths
    assert "/admin/metrics/integrations" in registered_paths
    assert "/admin/metrics/integrations/prometheus" in registered_paths

    user_a = SimpleNamespace(tenant_id="tenant-a", is_super_admin=False)
    assert admin_metrics_routes.get_integration_metrics_status_route(current_user=user_a) == DEFAULT_INTEGRATION_METRICS_CONFIG

    json_res = admin_metrics_routes.get_integration_metrics_route(
        provider="expo",
        operation="send_push",
        correlation_id="corr-adm-metrics",
        x_tenant_id="tenant-a",
        current_user=user_a,
        redis_client=redis,
    )
    assert json_res["tenant_id"] == "tenant-a"
    assert json_res["correlation_id"] == "corr-adm-metrics"
    assert json_res["dimensions"]["expo.send_push"]["calls"] == 2

    prom_res = admin_metrics_routes.get_integration_metrics_prometheus_route(
        correlation_id="corr-adm-prom",
        x_tenant_id="tenant-a",
        current_user=user_a,
        redis_client=redis,
    )
    assert 'fieldops_integration_calls_total{provider="expo",operation="send_push"} 2' in prom_res
    assert 'fieldops_integration_retry_total{provider="expo",operation="send_push"} 1' in prom_res

    with pytest.raises(HTTPException) as exc_403:
        admin_metrics_routes.get_integration_metrics_route(
            provider=None,
            operation=None,
            correlation_id="corr-forged",
            x_tenant_id="tenant-b",
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_403.value.status_code == 403
