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
    CalculateDistanceRequest,
    get_gps_distance_config_route,
    get_gps_distance_status_route,
    post_gps_distance_route,
)
from app.services import distance as distance_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.distance import DistanceScoringService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_DISTANCE_CALCULATION_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    calculate_distance_between_locations,
    get_distance_cache_key,
    get_distance_calculation_config,
    get_distance_calculation_status,
    haversine_distance,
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


def test_distance_contract_exports_validation_and_routes(monkeypatch):
    expected = {
        "status": "CALCULATED",
        "distance_unit": "km",
        "fallback": "haversine",
    }

    assert DEFAULT_DISTANCE_CALCULATION_CONFIG == expected
    assert calculate_distance_between_locations() == expected
    assert gmaps_mod.CalculateDistanceBetweenLocations() == expected
    assert gmaps_mod.Calculate_distance_between_locations() == expected
    assert get_distance_calculation_status() == expected
    assert distance_mod.DEFAULT_DISTANCE_CALCULATION_CONFIG == expected
    assert distance_mod.calculate_distance_between_locations() == expected
    assert distance_mod.get_distance_calculation_status() == expected
    assert get_gps_distance_status_route(authorization="Bearer tok") == expected

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyDistCfgKey123456")
    cfg = get_distance_calculation_config(tenant_id="tenant-a", correlation_id="corr-dist-cfg")
    assert cfg["distance_unit"] == "km"
    assert cfg["fallback"] == "haversine"
    assert get_gps_distance_config_route(
        correlation_id="corr-dist-cfg",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )["cache_ttl_seconds"] == 300

    # Invalid coordinate pairs raise INVALID_REQUEST / HTTP 422
    client = GoogleMapsClient(_DummyRedis())
    for bad_origin, bad_dest in (
        ({"lat": None, "lng": 77.6}, {"lat": 12.9, "lng": 77.5}),
        ({"lat": 95.0, "lng": 77.6}, {"lat": 12.9, "lng": 77.5}),
        ({"lat": 12.9, "lng": 77.6}, {"lat": 12.9, "lng": 190.0}),
    ):
        with pytest.raises(MapsAPIException) as exc_info:
            _run_sync(client.get_distance(bad_origin, bad_dest))
        assert exc_info.value.status_code == "INVALID_REQUEST"

    with pytest.raises(HTTPException) as bad_route:
        _run_sync(
            post_gps_distance_route(
                payload=CalculateDistanceRequest(
                    origin_lat=100.0,
                    origin_lng=77.6,
                    dest_lat=12.9,
                    dest_lng=77.5,
                ),
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=_DummyRedis(),
            )
        )
    assert bad_route.value.status_code == 422


def test_provider_distance_cache_and_distance_scoring_service(monkeypatch, caplog):
    secret_key = "AIzaSyDistanceSecret8888"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    redis = _DummyRedis()
    svc = DistanceScoringService()

    class _Resp:
        status = 200

        async def json(self):
            return {
                "status": "OK",
                "rows": [
                    {
                        "elements": [
                            {"status": "OK", "distance": {"value": 12345}}
                        ]
                    }
                ],
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Sess:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            return _Resp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    caplog.set_level(logging.INFO)
    with patch("aiohttp.ClientSession", _Sess):
        res = _run_sync(
            svc.calculate_distance(
                {"lat": 12.90, "lng": 77.50},
                {"lat": 13.00, "lng": 77.60},
                redis,
                tenant_id="tenant-a",
                entity_id="job-9",
                correlation_id="corr-dist-1",
            )
        )

    assert res["status"] == "CALCULATED"
    assert res["distance_unit"] == "km"
    assert res["distance_km"] == 12.345
    assert res["source"] == "google_maps"
    assert res["fallback_used"] is False
    assert res["cached"] is False
    assert res["correlation_id"] == "corr-dist-1"
    assert secret_key not in caplog.text

    cache_key = get_distance_cache_key(12.90, 77.50, 13.00, 77.60)
    assert cache_key in redis.data

    # Second call via DistanceScoringService.calculate_distance_score hits cache cleanly
    scored = _run_sync(
        svc.calculate_distance_score(
            {"lat": 12.90, "lng": 77.50},
            [{"id": "tech-1", "lat": 13.00, "lng": 77.60}],
            redis,
            tenant_id="tenant-a",
            correlation_id="corr-score-1",
        )
    )
    assert len(scored) == 1
    assert scored[0]["distance_km"] == 12.35
    assert scored[0]["distance_unit"] == "km"
    assert scored[0]["source"] == "cache"
    assert scored[0]["score"] == round(100 - (12.345 / 100 * 100), 2)


def test_haversine_fallback_rate_limit_timeout_and_tenant_isolation(monkeypatch, caplog):
    origin = {"lat": 12.90, "lng": 77.50}
    dest = {"lat": 13.00, "lng": 77.60}
    expected_hav = round(float(haversine_distance(12.90, 77.50, 13.00, 77.60)), 4)

    # 1. Missing API key falls back cleanly to Haversine
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    redis = _DummyRedis()
    res_no_key = _run_sync(
        post_gps_distance_route(
            payload=CalculateDistanceRequest(
                origin_lat=12.90,
                origin_lng=77.50,
                dest_lat=13.00,
                dest_lng=77.60,
                entity_id="job-hav-1",
            ),
            correlation_id="corr-hav-1",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
            redis_client=redis,
        )
    )
    assert res_no_key["distance_km"] == expected_hav
    assert res_no_key["source"] == "haversine"
    assert res_no_key["fallback_used"] is True
    assert res_no_key["fallback_reason"] == "missing_api_key"

    # 2. Rate limited falls back to Haversine without calling provider
    secret_key = "AIzaSyDistFallbackSecret123"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    client = GoogleMapsClient(redis, tenant_id="tenant-a", correlation_id="corr-rl-1")
    client.rate_limiter.allow_request = lambda: False
    res_rl = _run_sync(client.calculate_distance_with_metadata(origin, dest))
    assert res_rl["source"] == "haversine"
    assert res_rl["fallback_reason"] == "rate_limited"
    assert res_rl["distance_km"] == expected_hav

    # 3. Provider timeout falls back to Haversine & redacts secret key from logs
    client.rate_limiter.allow_request = lambda: True

    class _TimeoutSess:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            raise asyncio.TimeoutError(
                f"Timeout at https://maps.googleapis.com/maps/api/distancematrix/json?key={secret_key}"
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    caplog.set_level(logging.WARNING)
    with patch("aiohttp.ClientSession", _TimeoutSess):
        dist_km = _run_sync(client.get_distance(origin, dest))
    assert dist_km == expected_hav
    assert secret_key not in caplog.text

    # 4. Cross-tenant header rejected with 403
    with pytest.raises(HTTPException) as cross_exc:
        _run_sync(
            post_gps_distance_route(
                payload=CalculateDistanceRequest(
                    origin_lat=12.90,
                    origin_lng=77.50,
                    dest_lat=13.00,
                    dest_lng=77.60,
                ),
                x_tenant_id="tenant-b",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )
    assert cross_exc.value.status_code == 403
