import asyncio
import logging
import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import redis_client as redis_mod  # noqa: E402
from app.routes.admin_metrics import (  # noqa: E402
    get_maps_quota_config_route,
    get_maps_quota_metrics_route,
    get_maps_quota_status_route,
)
from app.routes.eta import get_maps_metrics  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_MAPS_QUOTA_MONITORING_CONFIG,
    AddAPIQuotaMonitoring,
    Add_api_quota_monitoring,
    GoogleMapsClient,
    MapsAPIException,
    add_api_quota_monitoring,
    add_maps_quota_monitoring,
    get_maps_quota_monitoring_config,
    get_maps_quota_monitoring_report,
    get_maps_quota_monitoring_status,
)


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

    def setex(self, key, ttl, val):
        self.data[key] = str(val)

    def incr(self, key, amount=1):
        new_val = int(float(self.data.get(key, 0))) + int(amount)
        self.data[key] = str(new_val)
        return new_val

    def incrbyfloat(self, key, val):
        new_val = float(self.data.get(key, 0.0)) + float(val)
        self.data[key] = str(new_val)
        return new_val

    def expire(self, key, ttl):
        return True

    def delete(self, key):
        self.data.pop(key, None)


def _user(tenant_id="tenant-a", user_id="ops-admin", is_super_admin=False):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id, is_super_admin=is_super_admin)


def _make_fake_session_factory(responses: list[tuple[int, dict] | Exception]):
    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status = status_code
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self):
            return self._payload

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, **kwargs):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return _FakeResp(nxt[0], nxt[1])

    return _FakeSession


def test_quota_monitoring_canonical_contract_and_reexports():
    expected = {
        "status": "MONITORED",
        "metrics": ["api_calls", "cache_hits", "latency", "rate_limit_failures"],
    }
    assert DEFAULT_MAPS_QUOTA_MONITORING_CONFIG == expected
    assert get_maps_quota_monitoring_status() == expected
    assert add_api_quota_monitoring() == expected
    assert AddAPIQuotaMonitoring() == expected
    assert Add_api_quota_monitoring() == expected
    assert add_maps_quota_monitoring() == expected
    assert redis_mod.get_maps_quota_monitoring_status() == expected
    assert redis_mod.add_api_quota_monitoring() == expected

    secret = "AIzaQuotaConfigSecret123"
    cfg = get_maps_quota_monitoring_config(
        env={
            "GOOGLE_MAPS_API_KEY": secret,
            "GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD": "4",
        },
        tenant_id="tenant-a",
        correlation_id="corr-qm-cfg",
    )
    assert cfg["status"] == "MONITORED"
    assert cfg["alert_threshold"] == 4
    assert cfg["coordinate_labels_excluded"] is True
    assert secret not in str(cfg)


def test_quota_monitoring_tracks_calls_hits_latency_and_excludes_coordinate_labels(monkeypatch):
    redis = _DummyRedis()
    secret = "AIzaQuotaTrackingKey456"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")

    ok_payload = {
        "status": "OK",
        "rows": [
            {
                "elements": [
                    {
                        "status": "OK",
                        "distance": {"value": 5400},
                        "duration": {"value": 480},
                        "duration_in_traffic": {"value": 600},
                    }
                ]
            }
        ],
    }
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory([(200, ok_payload)]),
    )

    client = GoogleMapsClient(redis, tenant_id="tenant-a", entity_id="job-51", correlation_id="corr-qm-1")
    # First call -> provider API call + latency recorded
    _run_sync(client.get_route_duration(12.9352, 77.6245, 12.9716, 77.5946))
    # Second call -> Redis cache hit recorded
    _run_sync(client.get_route_duration(12.9352, 77.6245, 12.9716, 77.5946))

    report = get_maps_quota_monitoring_report(
        redis,
        tenant_id="tenant-a",
        entity_id="job-51",
        correlation_id="corr-qm-1",
    )
    assert report["status"] == "MONITORED"
    assert report["metrics"] == ["api_calls", "cache_hits", "latency", "rate_limit_failures"]
    assert report["maps_api_calls_total"] == 1
    assert report["maps_api_cache_hits"] == 1
    assert report["cache_hit_ratio"] == 0.5
    assert report["maps_api_latency_count"] == 1
    assert report["maps_api_rate_limit_failures"] == 0
    assert report["quota_pressure_status"] == "OK"
    assert report["alert_active"] is False
    assert report["labels"]["coordinate_labels_excluded"] is True
    assert report["tenant_id"] == "tenant-a"
    assert report["correlation_id"] == "corr-qm-1"

    # Sensitive lat/lng coordinates must NEVER appear in Redis metrics:* keys
    metric_keys = [k for k in redis.data.keys() if k.startswith("metrics:")]
    assert len(metric_keys) >= 3
    for mkey in metric_keys:
        for coord_frag in ("12.9352", "77.6245", "12.9716", "77.5946"):
            assert coord_frag not in mkey

    # Sensitive API key must NEVER appear in report
    assert secret not in str(report)


def test_quota_monitoring_alerts_on_sustained_rate_limit_pressure_and_failures(monkeypatch, caplog):
    redis = _DummyRedis()
    secret = "AIzaQuotaAlertSecret789"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setenv("GOOGLE_MAPS_RATE_LIMIT", "1")
    monkeypatch.setenv("GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD", "3")

    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(
            [
                (429, {"status": "OVER_QUERY_LIMIT", "error_message": f"quota hit ?key={secret}"}),
            ]
        ),
    )

    client = GoogleMapsClient(redis, tenant_id="tenant-q", entity_id="dispatch-1", correlation_id="corr-qm-alert")

    with caplog.at_level(logging.WARNING):
        # Attempt 1: allowed by local limiter -> hits HTTP 429 -> rate_limit_429 failure #1
        with pytest.raises(MapsAPIException) as exc1:
            _run_sync(client.get_route_duration(12.91, 77.61, 12.98, 77.58))
        assert exc1.value.status_code == "maps_quota"

        # Attempts 2 & 3: rejected by local rate limiter -> rate_limit failures #2 and #3 (crosses threshold=3!)
        with pytest.raises(MapsAPIException):
            _run_sync(client.get_route_duration(12.92, 77.62, 12.99, 77.59))
        with pytest.raises(MapsAPIException):
            _run_sync(client.get_route_duration(12.93, 77.63, 13.00, 77.60))

    assert "Google Maps sustained quota/rate-limit pressure detected" in caplog.text
    assert secret not in caplog.text

    report = _run_sync(
        get_maps_metrics(
            correlation_id="corr-qm-rpt",
            x_tenant_id="tenant-q",
            redis_client=redis,
        )
    )
    assert report["status"] == "MONITORED"
    assert report["maps_api_rate_limit_failures"] == 3
    assert report["maps_api_failures_total"] == 3
    assert report["quota_pressure_status"] == "CRITICAL"
    assert report["alert_active"] is True
    assert report["quota_pressure_alerts_total"] >= 1
    assert report["correlation_id"] == "corr-qm-rpt"
    assert report["tenant_id"] == "tenant-q"
    for coord_frag in ("12.91", "77.61", "12.92", "77.62", "12.93", "77.63"):
        assert coord_frag not in str(report)
    assert secret not in str(report)


def test_quota_monitoring_admin_routes_tenant_isolation_and_redis_manager(monkeypatch):
    redis = _DummyRedis()
    secret = "AIzaAdminQuotaKey999"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)

    admin_a = _user("tenant-a", "adm-a", is_super_admin=False)
    super_admin = _user("tenant-root", "sa-1", is_super_admin=True)

    assert get_maps_quota_status_route(current_user=admin_a) == DEFAULT_MAPS_QUOTA_MONITORING_CONFIG

    cfg = get_maps_quota_config_route(
        correlation_id="corr-adm-cfg",
        x_tenant_id="tenant-a",
        current_user=admin_a,
    )
    assert cfg["status"] == "MONITORED"
    assert secret not in str(cfg)

    with pytest.raises(HTTPException) as bad_tenant_cfg:
        get_maps_quota_config_route(
            correlation_id="corr-adm-403",
            x_tenant_id="tenant-b",
            current_user=admin_a,
        )
    assert bad_tenant_cfg.value.status_code == 403

    redis.data["metrics:maps_api_calls_total"] = "12"
    redis.data["metrics:maps_api_cache_hits"] = "8"
    redis.data["metrics:maps_api_latency_seconds"] = "2.4"
    redis.data["metrics:maps_api_latency_count"] = "12"
    redis.data["metrics:maps_api_rate_limit_failures"] = "1"
    redis.data["metrics:maps_api_failures_total"] = "1"

    adm_report = get_maps_quota_metrics_route(
        correlation_id="corr-adm-qm",
        x_tenant_id="tenant-a",
        current_user=admin_a,
        redis_client=redis,
    )
    assert adm_report["maps_api_calls_total"] == 12
    assert adm_report["maps_api_cache_hits"] == 8
    assert adm_report["avg_latency_ms"] == 200.0
    assert adm_report["quota_pressure_status"] == "WARNING"
    assert adm_report["alert_active"] is False

    # Super admin can inspect across tenant header scopes
    sa_report = get_maps_quota_metrics_route(
        correlation_id="corr-sa-qm",
        x_tenant_id="tenant-b",
        current_user=super_admin,
        redis_client=redis,
    )
    assert sa_report["status"] == "MONITORED"

    # Non-super-admin cross-tenant denied (403)
    with pytest.raises(HTTPException) as bad_tenant_rpt:
        get_maps_quota_metrics_route(
            correlation_id="corr-adm-bad",
            x_tenant_id="tenant-b",
            current_user=admin_a,
            redis_client=redis,
        )
    assert bad_tenant_rpt.value.status_code == 403

    # RedisCacheManager degraded resilience snapshot
    mgr = redis_mod.RedisCacheManager.__new__(redis_mod.RedisCacheManager)
    mgr._degraded_mode = True
    mgr.get = lambda key: None
    degraded_snap = mgr.get_maps_quota_metrics(tenant_id="tenant-a", correlation_id="corr-deg")
    assert degraded_snap["status"] == "MONITORED"
    assert degraded_snap["redis_degraded_mode"] is True
    assert degraded_snap["maps_api_calls_total"] == 0
