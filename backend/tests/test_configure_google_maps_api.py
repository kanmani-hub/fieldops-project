import asyncio
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.routes.gps import (  # noqa: E402
    configure_google_maps_route,
    get_google_maps_config_route,
    get_google_maps_status_route,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_GOOGLE_MAPS_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    configure_google_maps_api,
    get_google_maps_config,
    get_google_maps_status,
    mask_google_maps_api_key,
    resolve_google_maps_runtime_settings,
    validate_google_maps_credentials,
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

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    def incrbyfloat(self, key, val):
        self.data[key] = str(float(self.data.get(key, 0.0)) + val)
        return float(self.data[key])

    def expire(self, key, ttl):
        return True

    def delete(self, key):
        self.data.pop(key, None)


def _user(tenant_id="tenant-a", user_id="disp-1"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id)


def test_google_maps_config_contract_exports_and_routes(monkeypatch):
    expected = {
        "status": "CONFIGURED",
        "provider": "Google Maps",
        "credential_source": "environment_secret",
    }

    assert DEFAULT_GOOGLE_MAPS_CONFIG == expected
    assert configure_google_maps_api() == expected
    assert gmaps_mod.ConfigureGoogleMapsAPI() == expected
    assert gmaps_mod.Configure_google_maps_api() == expected
    assert gmaps_mod.verify_google_maps_configuration() == expected
    assert get_google_maps_status() == expected
    assert get_google_maps_status_route(authorization="Bearer tok") == expected

    secret_key = "AIzaSyExampleKeyValueForTest998877"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_TIMEOUT_SECONDS", "4.5")
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "2")

    cfg = get_google_maps_config_route(
        correlation_id="corr-cfg-1",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )
    assert cfg["status"] == "CONFIGURED"
    assert cfg["provider"] == "Google Maps"
    assert cfg["credential_source"] == "environment_secret"
    assert cfg["tenant_id"] == "tenant-a"
    assert cfg["correlation_id"] == "corr-cfg-1"
    assert cfg["runtime"]["timeout_seconds"] == 4.5
    assert cfg["runtime"]["max_retries"] == 2
    assert cfg["credentials"]["valid"] is True
    assert cfg["credentials"]["masked_key"] == "AIza...8877"
    assert secret_key not in str(cfg)

    verified = configure_google_maps_route(
        payload={"entity_id": "job-44", "strict": True},
        correlation_id="corr-verify-1",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )
    assert verified["status"] == "CONFIGURED"
    assert verified["entity_id"] == "job-44"
    assert verified["correlation_id"] == "corr-verify-1"
    assert secret_key not in str(verified)


def test_missing_and_placeholder_api_key_behavior(monkeypatch, caplog):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    caplog.set_level(logging.INFO)

    # Non-strict check reports UNCONFIGURED cleanly without raising
    res = validate_google_maps_credentials(
        env={},
        strict=False,
        tenant_id="tenant-a",
        correlation_id="corr-missing-1",
    )
    assert res["configured"] is False
    assert res["valid"] is False
    assert res["key_present"] is False
    assert res["masked_key"] == "<unset>"
    assert res["reason_code"] == "GOOGLE_MAPS_API_KEY_MISSING"
    assert res["fallback_available"] is True

    # Strict startup / strict configure fails cleanly
    with pytest.raises(MapsAPIException) as exc_info:
        GoogleMapsClient(_DummyRedis(), strict_startup=True, env={})
    assert exc_info.value.status_code == "MISSING_API_KEY"

    with pytest.raises(HTTPException) as http_exc:
        configure_google_maps_route(
            payload={"strict": True},
            correlation_id="corr-missing-2",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
        )
    assert http_exc.value.status_code == 503

    # Non-strict client still falls back to Haversine when key is missing
    fallback_client = GoogleMapsClient(_DummyRedis(), env={})
    assert fallback_client.api_key == ""
    dist = _run_sync(
        fallback_client.get_distance(
            {"lat": 12.90, "lng": 80.12},
            {"lat": 13.00, "lng": 80.25},
        )
    )
    assert dist > 0

    # Placeholder rejected in production
    with pytest.raises(MapsAPIException) as prod_exc:
        validate_google_maps_credentials(
            env={"APP_ENV": "production", "GOOGLE_MAPS_API_KEY": "changeme"},
            strict=True,
            correlation_id="corr-prod-placeholder",
        )
    assert prod_exc.value.status_code == "INVALID_API_KEY"


def test_runtime_bounds_bounded_timeouts_logging_and_secret_redaction(monkeypatch, caplog):
    # Invalid timeout / retries / URL rejected cleanly
    with pytest.raises(ValueError, match="GOOGLE_MAPS_TIMEOUT_SECONDS"):
        resolve_google_maps_runtime_settings(env={"GOOGLE_MAPS_TIMEOUT_SECONDS": "120"})
    with pytest.raises(ValueError, match="GOOGLE_MAPS_MAX_RETRIES"):
        resolve_google_maps_runtime_settings(env={"GOOGLE_MAPS_MAX_RETRIES": "12"})
    with pytest.raises(ValueError, match="GOOGLE_MAPS_BASE_URL"):
        resolve_google_maps_runtime_settings(env={"GOOGLE_MAPS_BASE_URL": "ftp://maps.example.com"})

    secret_key = "AIzaSySecretKeyDoNotLeak123456"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_TIMEOUT_SECONDS", "3.5")
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "2")

    client = GoogleMapsClient(
        _DummyRedis(),
        tenant_id="tenant-a",
        entity_id="job-88",
        correlation_id="corr-op-88",
    )
    assert client.timeout_seconds == 3.5
    assert client.max_retries == 2
    assert mask_google_maps_api_key(secret_key) == "AIza...3456"

    captured_timeouts = []

    class _FakeResp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status = status

        async def json(self):
            return self._payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self, timeout=None, **kwargs):
            captured_timeouts.append(timeout)

        def get(self, url, params=None, **kwargs):
            return _FakeResp(
                {
                    "status": "OK",
                    "rows": [
                        {
                            "elements": [
                                {
                                    "distance": {"value": 4200},
                                    "duration": {"value": 600},
                                    "duration_in_traffic": {"value": 720},
                                    "status": "OK",
                                }
                            ]
                        }
                    ],
                },
                status=200,
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    caplog.set_level(logging.INFO)
    with patch("aiohttp.ClientSession", _FakeSession):
        res = _run_sync(client.get_route_duration(12.90, 80.12, 12.95, 80.18))

    assert res["distance_meters"] == 4200
    assert len(captured_timeouts) == 1
    assert captured_timeouts[0].total == 3.5
    assert secret_key not in caplog.text
    assert any(getattr(r, "correlation_id", None) == "corr-op-88" for r in caplog.records)
    assert any(getattr(r, "tenant_id", None) == "tenant-a" for r in caplog.records)

    # Timeout/network failure carrying raw key in URL must redact key in logs and exception
    class _SecretLeakingTimeoutSession:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            raise asyncio.TimeoutError(
                f"Timeout hitting https://maps.googleapis.com/maps/api/distancematrix/json?key={secret_key}"
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def _no_sleep(*args, **kwargs):
        return None

    caplog.clear()
    with patch("aiohttp.ClientSession", _SecretLeakingTimeoutSession), patch("asyncio.sleep", _no_sleep):
        with pytest.raises(MapsAPIException) as err_exc:
            _run_sync(client.get_route_duration(12.91, 80.13, 12.96, 80.19))

    assert err_exc.value.status_code == "maps_timeout"
    assert secret_key not in err_exc.value.message
    assert secret_key not in caplog.text


def test_tenant_isolation_and_bad_route_runtime_config(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyTenantIsoTestKey9999")

    with pytest.raises(HTTPException) as cross_get:
        get_google_maps_config_route(
            x_tenant_id="tenant-b",
            current_user=_user("tenant-a"),
        )
    assert cross_get.value.status_code == 403

    with pytest.raises(HTTPException) as cross_post:
        configure_google_maps_route(
            payload={"tenant_id": "tenant-b"},
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
        )
    assert cross_post.value.status_code == 403

    monkeypatch.setenv("GOOGLE_MAPS_TIMEOUT_SECONDS", "999")
    with pytest.raises(HTTPException) as bad_cfg:
        get_google_maps_config_route(
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
        )
    assert bad_cfg.value.status_code == 422
