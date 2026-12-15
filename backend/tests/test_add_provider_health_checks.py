import json
import os
import sys
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import main as app_main  # noqa: E402
from app.routes import admin_metrics as admin_metrics_routes  # noqa: E402
from app.routes import health as health_routes  # noqa: E402
from app.runtime.metrics import runtime_metrics_collector  # noqa: E402
from app.services import fcm as fcm_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services import provider_health as health_mod  # noqa: E402
from app.services.provider_health import (  # noqa: E402
    DEFAULT_PROVIDER_HEALTH_CONFIG,
    PROVIDER_HEALTH_STATES,
    SUPPORTED_HEALTH_PROVIDERS,
    AddProviderHealthChecks,
    Add_provider_health_checks,
    add_provider_health_checks,
    check_all_providers_health,
    check_provider_health,
    format_provider_health_prometheus,
    get_provider_health_config,
    get_provider_health_status,
    normalize_health_provider,
    record_provider_circuit_state,
)
from app.services.sms import twilio_service as twilio_mod  # noqa: E402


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

    def incr(self, key, amount=1):
        new_val = int(float(self.data.get(key, 0))) + int(amount)
        self.data[key] = str(new_val)
        return new_val


def _configured_env() -> dict[str, str]:
    sa_json = json.dumps(
        {
            "project_id": "fieldops-prod",
            "client_email": "fcm@fieldops-prod.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\nSECRET_PRIVATE_KEY_BODY\n-----END PRIVATE KEY-----",
        }
    )
    return {
        "FIREBASE_SERVICE_ACCOUNT_JSON": sa_json,
        "EXPO_ACCESS_TOKEN": "expo_secret_tok_1234567890",
        "TWILIO_DRY_RUN": "false",
        "TWILIO_TEST_MODE": "false",
        "TWILIO_ACCOUNT_SID": ("AC" + "1122334455667788" + "9900aabbccddeeff"),
        "TWILIO_AUTH_TOKEN": "twilio_super_secret_auth_token_999",
        "TWILIO_PHONE_NUMBER": "+919876543210",
        "SENDGRID_TEST_MODE": "false",
        "SENDGRID_API_KEY": "SG.SuperSecretSendgridKey123.abcdef456",
        "SENDGRID_FROM_EMAIL": "alerts-secret@fieldops.io",
        "GOOGLE_MAPS_API_KEY": "AIzaSuperSecretGoogleMapsKey987654",
    }


def test_provider_health_canonical_contract_and_reexports():
    expected = {
        "status": "ENABLED",
        "health_states": ["READY", "DEGRADED", "UNAVAILABLE"],
    }
    assert DEFAULT_PROVIDER_HEALTH_CONFIG == expected
    assert list(PROVIDER_HEALTH_STATES) == expected["health_states"]
    assert get_provider_health_status() == expected
    assert add_provider_health_checks() == expected
    assert AddProviderHealthChecks() == expected
    assert Add_provider_health_checks() == expected

    # Re-exported cleanly from FCM, Twilio, SendGrid/Notification, and Google Maps services
    assert fcm_mod.add_provider_health_checks() == expected
    assert twilio_mod.add_provider_health_checks() == expected
    assert notif_mod.add_provider_health_checks() == expected
    assert gmaps_mod.add_provider_health_checks() == expected

    # Alias normalization & invalid provider validation
    assert normalize_health_provider("maps") == "google_maps"
    assert normalize_health_provider("sms") == "twilio"
    assert normalize_health_provider("email") == "sendgrid"
    assert normalize_health_provider("expo") == "fcm"
    with pytest.raises(ValueError):
        normalize_health_provider("")
    with pytest.raises(ValueError):
        normalize_health_provider("unknown_provider")


def test_distinguishes_config_readiness_from_live_availability_without_unsafe_live_calls():
    redis = _DummyRedis()
    env = _configured_env()

    # 1. All 4 configured & no active faults -> READY without sending any live requests
    report = check_all_providers_health(
        redis_client=redis,
        env=env,
        tenant_id="tenant-a",
        entity_id="job-101",
        correlation_id="corr-health-all-ok",
    )
    assert report["status"] == "ENABLED"
    assert report["overall_state"] == "READY"
    assert report["unsafe_live_calls_performed"] is False
    assert report["counts"] == {"ready": 4, "degraded": 0, "unavailable": 0}
    assert report["tenant_id"] == "tenant-a"
    assert report["entity_id"] == "job-101"
    assert report["correlation_id"] == "corr-health-all-ok"
    for prov in SUPPORTED_HEALTH_PROVIDERS:
        entry = report["providers"][prov]
        assert entry["state"] == "READY"
        assert entry["config_ready"] is True
        assert entry["config_readiness"] == "CONFIGURED"
        assert entry["live_available"] is True
        assert entry["live_availability"] == "AVAILABLE"
        assert entry["unsafe_live_call_performed"] is False

    # 2. Test/dry-run simulation mode distinguishes TEST_MODE config readiness from live production readiness
    test_mode_env = {**env, "TWILIO_DRY_RUN": "true", "SENDGRID_TEST_MODE": "true"}
    tw_sim = check_provider_health("twilio", redis_client=redis, env=test_mode_env, tenant_id="tenant-a")
    sg_sim = check_provider_health("sendgrid", redis_client=redis, env=test_mode_env, tenant_id="tenant-a")
    assert tw_sim["config_ready"] is True
    assert tw_sim["config_readiness"] == "TEST_MODE"
    assert tw_sim["state"] == "DEGRADED"
    assert sg_sim["config_readiness"] == "TEST_MODE"
    assert sg_sim["state"] == "DEGRADED"

    # 3. Missing credentials -> config_ready=False & UNAVAILABLE
    empty_report = check_all_providers_health(
        redis_client=redis,
        env={},
        tenant_id="tenant-a",
        correlation_id="corr-empty-env",
    )
    assert empty_report["overall_state"] == "UNAVAILABLE"
    assert empty_report["config_ready_count"] == 0
    assert empty_report["counts"]["unavailable"] == 4

    # 4. Configured credentials + failing live probe -> CONFIGURED config_readiness vs UNAVAILABLE live_availability
    failing_probe = check_provider_health(
        "fcm",
        redis_client=redis,
        env=env,
        live_probe=lambda: (_ for _ in ()).throw(TimeoutError("Push gateway probe timed out")),
        tenant_id="tenant-a",
        correlation_id="corr-probe-fail",
    )
    assert failing_probe["config_ready"] is True
    assert failing_probe["config_readiness"] == "CONFIGURED"
    assert failing_probe["live_available"] is False
    assert failing_probe["live_availability"] == "UNAVAILABLE"
    assert failing_probe["state"] == "UNAVAILABLE"


def test_secret_and_credential_redaction_in_health_and_monitoring_outputs():
    redis = _DummyRedis()
    env = _configured_env()
    secrets_to_block = [
        "AIzaSuperSecretGoogleMapsKey987654",
        "SG.SuperSecretSendgridKey123.abcdef456",
        "twilio_super_secret_auth_token_999",
        ("AC" + "1122334455667788" + "9900aabbccddeeff"),
        "SECRET_PRIVATE_KEY_BODY",
        "expo_secret_tok_1234567890",
        "alerts-secret@fieldops.io",
        "+919876543210",
    ]

    report = check_all_providers_health(
        redis_client=redis,
        env=env,
        live_probes={
            "google_maps": lambda: (_ for _ in ()).throw(
                RuntimeError("Auth error ?key=AIzaSuperSecretGoogleMapsKey987654 Bearer twilio_super_secret_auth_token_999")
            )
        },
        tenant_id="tenant-a",
        correlation_id="corr-secret-check",
    )
    prom_text = format_provider_health_prometheus(report)
    serialized = json.dumps(report) + "\n" + prom_text

    for secret in secrets_to_block:
        assert secret not in serialized
    for key_name in ("api_key", "auth_token", "private_key", "service_account_json", "account_sid"):
        assert f'"{key_name}"' not in serialized


def test_tracks_degraded_open_circuit_quota_pressure_and_failure_spikes():
    redis = _DummyRedis()
    env = _configured_env()

    # 1. Open Google Maps circuit breaker -> DEGRADED state
    record_provider_circuit_state(
        redis,
        provider="google_maps",
        circuit_state="OPEN",
        ttl_seconds=60,
        tenant_id="tenant-a",
        correlation_id="corr-cb-open",
    )
    maps_open = check_provider_health("google_maps", redis_client=redis, env=env, tenant_id="tenant-a")
    assert maps_open["config_ready"] is True
    assert maps_open["circuit_state"] == "OPEN"
    assert maps_open["live_available"] is False
    assert maps_open["live_availability"] == "DEGRADED"
    assert maps_open["state"] == "DEGRADED"
    assert "circuit_open" in maps_open["degraded_reasons"]

    # Mixed overall platform state (3 READY + 1 DEGRADED -> overall DEGRADED)
    mixed_report = check_all_providers_health(redis_client=redis, env=env, tenant_id="tenant-a")
    assert mixed_report["overall_state"] == "DEGRADED"
    assert mixed_report["counts"] == {"ready": 3, "degraded": 1, "unavailable": 0}

    # Closing circuit restores READY
    record_provider_circuit_state(
        redis,
        provider="google_maps",
        circuit_state="CLOSED",
        tenant_id="tenant-a",
    )
    maps_closed = check_provider_health("google_maps", redis_client=redis, env=env, tenant_id="tenant-a")
    assert maps_closed["state"] == "READY"
    assert maps_closed["circuit_state"] == "CLOSED"

    # 2. Quota pressure & elevated timeout/terminal failure counters trigger DEGRADED
    redis.setex("metrics:maps_quota_pressure_active", 300, "1")
    redis.data["metrics:provider_timeouts_by_provider:twilio"] = "4"
    redis.data["metrics:integration_retry_terminal_total:email"] = "3"

    degraded_report = check_all_providers_health(redis_client=redis, env=env, tenant_id="tenant-a")
    assert degraded_report["providers"]["google_maps"]["state"] == "DEGRADED"
    assert "quota_pressure_active" in degraded_report["providers"]["google_maps"]["degraded_reasons"]
    assert degraded_report["providers"]["twilio"]["state"] == "DEGRADED"
    assert "elevated_timeouts" in degraded_report["providers"]["twilio"]["degraded_reasons"]
    assert degraded_report["providers"]["sendgrid"]["state"] == "DEGRADED"
    assert "elevated_terminal_failures" in degraded_report["providers"]["sendgrid"]["degraded_reasons"]

    # Invalid circuit state rejected
    with pytest.raises(ValueError):
        record_provider_circuit_state(redis, provider="twilio", circuit_state="BROKEN")


def test_monitoring_metrics_routes_and_tenant_authorization(monkeypatch):
    redis = _DummyRedis()
    env = _configured_env()
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    # Trigger health check and confirm Redis + MetricsCollector snapshot + Prometheus export
    report = add_provider_health_checks(
        redis_client=redis,
        tenant_id="tenant-a",
        entity_id="job-mon-1",
        correlation_id="corr-mon-1",
        run_checks=True,
    )
    assert report["overall_state"] == "READY"
    assert int(redis.get("metrics:provider_health_checks_total")) == 4
    assert redis.get("metrics:provider_health_state:twilio") == "READY"
    assert redis.get("metrics:provider_health_state_code:google_maps") == "2"

    collector_snap = runtime_metrics_collector.snapshot()
    assert "provider_health" in collector_snap
    for prov in SUPPORTED_HEALTH_PROVIDERS:
        assert collector_snap["provider_health"][prov]["state"] == "READY"

    prom = format_provider_health_prometheus(report)
    assert 'fieldops_provider_health_state{provider="fcm",circuit_state="CLOSED"} 2' in prom
    assert 'fieldops_provider_health_state{provider="google_maps",circuit_state="CLOSED"} 2' in prom
    assert 'fieldops_provider_config_ready{provider="sendgrid"} 1' in prom

    # Verify routes are registered on FastAPI app
    registered_paths = {getattr(r, "path", None) for r in app_main.app.routes}
    assert "/health" in registered_paths
    assert "/health/providers" in registered_paths
    assert "/health/providers/status" in registered_paths
    assert "/health/providers/config" in registered_paths
    assert "/admin/metrics/providers/status" in registered_paths
    assert "/admin/metrics/providers/health" in registered_paths
    assert "/admin/metrics/providers/prometheus" in registered_paths

    # Route handler calls + tenant isolation + validation
    user_a = SimpleNamespace(tenant_id="tenant-a", is_super_admin=False)
    assert health_routes.get_platform_liveness_health()["status"] == "ok"
    assert health_routes.get_provider_health_status_route(current_user=user_a) == DEFAULT_PROVIDER_HEALTH_CONFIG

    cfg_res = health_routes.get_provider_health_config_route(
        correlation_id="corr-rt-cfg",
        x_tenant_id="tenant-a",
        current_user=user_a,
    )
    assert cfg_res["tenant_id"] == "tenant-a"
    assert cfg_res["correlation_id"] == "corr-rt-cfg"

    filtered_res = health_routes.get_providers_health_route(
        provider="maps",
        correlation_id="corr-rt-health",
        x_tenant_id="tenant-a",
        current_user=user_a,
        redis_client=redis,
    )
    assert filtered_res["overall_state"] == "READY"
    assert list(filtered_res["providers"].keys()) == ["google_maps"]
    assert filtered_res["correlation_id"] == "corr-rt-health"

    # Cross-tenant forging denied (HTTP 403) across both /health and /admin/metrics
    with pytest.raises(HTTPException) as exc_403:
        health_routes.get_providers_health_route(
            provider=None,
            correlation_id="corr-forged",
            x_tenant_id="tenant-b",
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_403.value.status_code == 403

    with pytest.raises(HTTPException) as exc_metrics_403:
        admin_metrics_routes.get_providers_health_metric_route(
            provider=None,
            correlation_id="corr-forged",
            x_tenant_id="tenant-b",
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_metrics_403.value.status_code == 403

    # Invalid provider query raises HTTP 422
    with pytest.raises(HTTPException) as exc_422:
        health_routes.get_providers_health_route(
            provider="invalid_provider",
            correlation_id="corr-bad-prov",
            x_tenant_id="tenant-a",
            current_user=user_a,
            redis_client=redis,
        )
    assert exc_422.value.status_code == 422

    # Admin metrics & Prometheus endpoints work cleanly
    metrics_json = admin_metrics_routes.get_providers_health_metric_route(
        provider=None,
        correlation_id="corr-adm-1",
        x_tenant_id="tenant-a",
        current_user=user_a,
        redis_client=redis,
    )
    assert metrics_json["overall_state"] == "READY"
    prom_out = admin_metrics_routes.get_providers_health_prometheus_route(
        correlation_id="corr-prom-1",
        x_tenant_id="tenant-a",
        current_user=user_a,
        redis_client=redis,
    )
    assert "fieldops_provider_health_state" in prom_out
