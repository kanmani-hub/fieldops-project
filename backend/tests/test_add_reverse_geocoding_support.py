import asyncio
import logging
import math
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
    ReverseGeocodeRequest,
    get_gps_reverse_geocode_config_route,
    get_gps_reverse_geocode_status_route,
    post_gps_reverse_geocode_route,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_REVERSE_GEOCODING_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    add_reverse_geocoding_support,
    format_customer_address_presentation,
    get_reverse_geocode_cache_key,
    get_reverse_geocoding_config,
    get_reverse_geocoding_status,
    validate_coordinates,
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


def test_reverse_geocoding_contract_exports_and_coordinate_validation(monkeypatch):
    expected = {
        "status": "SUPPORTED",
        "operation": "reverse_geocode",
        "result": "address",
    }

    assert DEFAULT_REVERSE_GEOCODING_CONFIG == expected
    assert add_reverse_geocoding_support() == expected
    assert gmaps_mod.AddReverseGeocodingSupport() == expected
    assert gmaps_mod.Add_reverse_geocoding_support() == expected
    assert get_reverse_geocoding_status() == expected
    assert get_gps_reverse_geocode_status_route(authorization="Bearer tok") == expected

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyReverseGeoKey12345")
    cfg = get_reverse_geocoding_config(tenant_id="tenant-a", correlation_id="corr-rev-cfg-1")
    assert cfg["operation"] == "reverse_geocode"
    assert cfg["separates_internal_coordinates_and_customer_presentation"] is True
    assert get_gps_reverse_geocode_config_route(
        correlation_id="corr-rev-cfg-1",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )["handles_zero_results"] is True

    # Coordinate range validation
    assert validate_coordinates(12.9716, 77.5946) == (12.9716, 77.5946)
    for bad_lat, bad_lng in (
        (91.0, 77.5),
        (-90.1, 77.5),
        (12.9, 180.5),
        (12.9, -181.0),
        (math.nan, 77.5),
        (12.9, math.inf),
        (True, 77.5),
        ("bad", 77.5),
    ):
        with pytest.raises(MapsAPIException) as exc_info:
            validate_coordinates(bad_lat, bad_lng)
        assert exc_info.value.status_code == "INVALID_REQUEST"


def test_reverse_geocode_normalized_address_caching_and_presentation_separation(monkeypatch, caplog):
    secret_key = "AIzaSyReverseSecretKey9999"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    redis = _DummyRedis()
    client = GoogleMapsClient(redis, tenant_id="tenant-a", entity_id="job-55", correlation_id="corr-rev-1")

    ok_payload = {
        "status": "OK",
        "results": [
            {
                "formatted_address": "12 MG Road, Ashok Nagar, Bengaluru, Karnataka 560001, India",
                "place_id": "pl-mg-1",
                "geometry": {"location_type": "ROOFTOP"},
                "address_components": [
                    {"long_name": "12", "types": ["street_number"]},
                    {"long_name": "MG Road", "types": ["route"]},
                    {"long_name": "Bengaluru", "types": ["locality"]},
                    {"long_name": "Karnataka", "types": ["administrative_area_level_1"]},
                    {"long_name": "560001", "types": ["postal_code"]},
                    {"long_name": "India", "types": ["country"]},
                ],
            }
        ],
    }

    def _make_session(payload, status=200):
        class _Resp:
            def __init__(self):
                self.status = status

            async def json(self):
                return payload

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

        return _Sess

    caplog.set_level(logging.INFO)
    # 1. Internal caller receives normalized address AND separate internal_coordinates
    with patch("aiohttp.ClientSession", _make_session(ok_payload)):
        internal_res = _run_sync(client.reverse_geocode(12.9756, 77.6066, language="en"))

    assert internal_res["status"] == "SUPPORTED"
    assert internal_res["operation"] == "reverse_geocode"
    assert internal_res["result"] == "address"
    assert internal_res["provider_status"] == "OK"
    assert internal_res["resolution_status"] == "RESOLVED"
    assert internal_res["address"]["street"] == "12 MG Road"
    assert internal_res["address"]["city"] == "Bengaluru"
    assert internal_res["address"]["state"] == "Karnataka"
    assert internal_res["address"]["postal_code"] == "560001"
    assert internal_res["address"]["country"] == "India"
    assert internal_res["internal_coordinates"] == {"latitude": 12.9756, "longitude": 77.6066}
    assert internal_res["customer_presentation"]["precision"] == "area"
    assert internal_res["customer_presentation"]["display_address"] == "Bengaluru, Karnataka, India"
    assert internal_res["customer_presentation"]["exposes_internal_coordinates"] is False
    assert secret_key not in caplog.text
    assert "12.9756" not in caplog.text

    cache_key = get_reverse_geocode_cache_key(12.9756, 77.6066, language="en")
    assert cache_key in redis.data
    assert "12.9756" not in cache_key

    # 2. Customer-facing route hides raw internal coordinates and respects presentation rule
    cust_res = _run_sync(
        post_gps_reverse_geocode_route(
            payload=ReverseGeocodeRequest(
                latitude=12.9756,
                longitude=77.6066,
                language="en",
                audience="customer",
                include_street=False,
                entity_id="job-55",
            ),
            correlation_id="corr-cust-rev",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
            redis_client=redis,
        )
    )
    assert cust_res["cached"] is True
    assert cust_res["internal_coordinates"] is None
    assert cust_res["customer_presentation"]["precision"] == "area"
    assert "12 MG Road" not in (cust_res["customer_presentation"]["display_address"] or "")

    # Pure presentation formatter check with include_street=True
    pres_street = format_customer_address_presentation(
        formatted_address="12 MG Road, Bengaluru",
        city="Bengaluru",
        state="Karnataka",
        country="India",
        postal_code="560001",
        include_street=True,
    )
    assert pres_street["precision"] == "street"
    assert pres_street["display_address"] == "12 MG Road, Bengaluru"
    assert pres_street["exposes_internal_coordinates"] is False


def test_reverse_geocode_zero_results_failures_and_tenant_isolation(monkeypatch, caplog):
    secret_key = "AIzaSyRevFailKey55555"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "2")
    redis = _DummyRedis()

    # 1. ZERO_RESULTS handled cleanly
    class _ZeroSess:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            class _Resp:
                status = 200

                async def json(self):
                    return {"status": "ZERO_RESULTS", "results": []}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

            return _Resp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    with patch("aiohttp.ClientSession", _ZeroSess):
        zero_res = _run_sync(
            post_gps_reverse_geocode_route(
                payload=ReverseGeocodeRequest(latitude=0.0, longitude=0.0, audience="customer"),
                correlation_id="corr-zero-rev",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )
    assert zero_res["provider_status"] == "ZERO_RESULTS"
    assert zero_res["resolution_status"] == "NO_RESULT"
    assert zero_res["formatted_address"] is None
    assert zero_res["internal_coordinates"] is None

    # 2. Timeout -> HTTP 504 with key redacted
    class _TimeoutSess:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            raise asyncio.TimeoutError(
                f"Timed out https://maps.googleapis.com/maps/api/geocode/json?key={secret_key}"
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def _no_sleep(*args, **kwargs):
        return None

    caplog.set_level(logging.ERROR)
    with patch("aiohttp.ClientSession", _TimeoutSess), patch("asyncio.sleep", _no_sleep):
        with pytest.raises(HTTPException) as to_exc:
            _run_sync(
                post_gps_reverse_geocode_route(
                    payload=ReverseGeocodeRequest(latitude=12.91, longitude=77.61),
                    correlation_id="corr-rev-timeout",
                    x_tenant_id="tenant-a",
                    current_user=_user("tenant-a"),
                    redis_client=redis,
                )
            )
    assert to_exc.value.status_code == 504
    assert secret_key not in str(to_exc.value.detail)
    assert secret_key not in caplog.text

    # 3. Cross-tenant & invalid audience checks
    with pytest.raises(HTTPException) as cross_exc:
        _run_sync(
            post_gps_reverse_geocode_route(
                payload=ReverseGeocodeRequest(latitude=12.91, longitude=77.61),
                x_tenant_id="tenant-b",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )
    assert cross_exc.value.status_code == 403

    with pytest.raises(HTTPException) as bad_aud:
        _run_sync(
            post_gps_reverse_geocode_route(
                payload=ReverseGeocodeRequest(latitude=12.91, longitude=77.61, audience="public_leak"),
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )
    assert bad_aud.value.status_code == 422
