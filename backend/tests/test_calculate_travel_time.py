import asyncio
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import GPSPing, Job, Technician  # noqa: E402
from app.routes.gps import (  # noqa: E402
    CalculateTravelTimeRequest,
    get_gps_travel_time_config_route,
    get_gps_travel_time_status_route,
    post_gps_travel_time_route,
)
from app.services import eta_service as eta_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.eta_service import ETAService  # noqa: E402
from app.services.fallback_eta_service import FallbackETAService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_TRAVEL_TIME_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    calculate_travel_time,
    get_travel_time_config,
    get_travel_time_status,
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


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Job.__table__.create(bind=engine)
    Technician.__table__.create(bind=engine)
    GPSPing.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _user(tenant_id="tenant-a", user_id="disp-1"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id)


def test_travel_time_contract_exports_validation_and_routes(monkeypatch):
    expected = {
        "status": "CALCULATED",
        "duration_unit": "minutes",
    }

    assert DEFAULT_TRAVEL_TIME_CONFIG == expected
    assert calculate_travel_time() == expected
    assert gmaps_mod.CalculateTravelTime() == expected
    assert gmaps_mod.Calculate_travel_time() == expected
    assert get_travel_time_status() == expected
    assert eta_mod.DEFAULT_TRAVEL_TIME_CONFIG == expected
    assert eta_mod.calculate_travel_time() == expected
    assert eta_mod.get_travel_time_status() == expected
    assert get_gps_travel_time_status_route(authorization="Bearer tok") == expected

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyTravelTimeCfg123456")
    cfg = get_travel_time_config(tenant_id="tenant-a", correlation_id="corr-tt-cfg")
    assert cfg["duration_unit"] == "minutes"
    assert cfg["supports_traffic_duration"] is True
    assert get_gps_travel_time_config_route(
        correlation_id="corr-tt-cfg",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )["cache_ttl_seconds"] == 300

    # Invalid coordinates rejected
    client = GoogleMapsClient(_DummyRedis())
    with pytest.raises(MapsAPIException) as bad_coord:
        _run_sync(client.calculate_travel_time({"lat": 91.0, "lng": 77.5}, {"lat": 12.9, "lng": 77.6}))
    assert bad_coord.value.status_code == "INVALID_REQUEST"

    with pytest.raises(ValueError):
        FallbackETAService().calculate_fallback_eta(95.0, 77.5, 12.9, 77.6, reason="test")

    with pytest.raises(HTTPException) as bad_route:
        _run_sync(
            post_gps_travel_time_route(
                payload=CalculateTravelTimeRequest(
                    origin_lat=12.9,
                    origin_lng=200.0,
                    dest_lat=13.0,
                    dest_lng=77.6,
                ),
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=_DummyRedis(),
            )
        )
    assert bad_route.value.status_code == 422


def test_travel_time_provider_caching_and_fallback(monkeypatch, caplog):
    secret_key = "AIzaSyTravelSecretKey777"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "2")
    redis = _DummyRedis()

    class _Resp:
        status = 200

        async def json(self):
            return {
                "status": "OK",
                "rows": [
                    {
                        "elements": [
                            {
                                "status": "OK",
                                "distance": {"value": 9000},
                                "duration": {"value": 900},
                                "duration_in_traffic": {"value": 1200},
                            }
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
            post_gps_travel_time_route(
                payload=CalculateTravelTimeRequest(
                    origin_lat=12.90,
                    origin_lng=77.50,
                    dest_lat=12.98,
                    dest_lng=77.58,
                    entity_id="job-tt-1",
                ),
                correlation_id="corr-tt-1",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )

    assert res["status"] == "CALCULATED"
    assert res["duration_unit"] == "minutes"
    assert res["duration_minutes"] == 20.0
    assert res["base_duration_minutes"] == 15.0
    assert res["traffic_delay_minutes"] == 5.0
    assert res["distance_km"] == 9.0
    assert res["cached"] is False
    assert res["fallback_used"] is False
    assert res["correlation_id"] == "corr-tt-1"
    assert secret_key not in caplog.text

    # Second call uses cache cleanly even if provider is unreachable
    res_cached = _run_sync(
        post_gps_travel_time_route(
            payload=CalculateTravelTimeRequest(
                origin_lat=12.90,
                origin_lng=77.50,
                dest_lat=12.98,
                dest_lng=77.58,
                entity_id="job-tt-1",
            ),
            correlation_id="corr-tt-2",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
            redis_client=redis,
        )
    )
    assert res_cached["cached"] is True
    assert res_cached["source"] == "cache"
    assert res_cached["duration_minutes"] == 20.0

    # Timeout triggers FallbackETAService when allow_fallback=True, raises 504 when allow_fallback=False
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

    async def _no_sleep(*args, **kwargs):
        return None

    with patch("aiohttp.ClientSession", _TimeoutSess), patch("asyncio.sleep", _no_sleep):
        fb_res = _run_sync(
            post_gps_travel_time_route(
                payload=CalculateTravelTimeRequest(
                    origin_lat=12.91,
                    origin_lng=77.51,
                    dest_lat=12.99,
                    dest_lng=77.59,
                    allow_fallback=True,
                ),
                correlation_id="corr-tt-fb",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                redis_client=redis,
            )
        )
        assert fb_res["status"] == "CALCULATED"
        assert fb_res["duration_unit"] == "minutes"
        assert fb_res["fallback_used"] is True
        assert fb_res["fallback_reason"] == "maps_timeout"
        assert fb_res["duration_minutes"] > 0

        with pytest.raises(HTTPException) as strict_exc:
            _run_sync(
                post_gps_travel_time_route(
                    payload=CalculateTravelTimeRequest(
                        origin_lat=12.92,
                        origin_lng=77.52,
                        dest_lat=13.00,
                        dest_lng=77.60,
                        allow_fallback=False,
                    ),
                    correlation_id="corr-tt-strict",
                    x_tenant_id="tenant-a",
                    current_user=_user("tenant-a"),
                    redis_client=redis,
                )
            )
        assert strict_exc.value.status_code == 504
        assert secret_key not in str(strict_exc.value.detail)
        assert secret_key not in caplog.text


def test_eta_service_travel_time_and_tenant_isolation(sqlite_db, monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyEtaServiceTest999")
    redis = _DummyRedis()
    now = datetime.now(timezone.utc)

    # Prevent GPSPing after_insert hook from reaching local PostgreSQL or Celery broker in tests
    monkeypatch.setattr("app.redis_client.get_redis_client", lambda: redis)
    monkeypatch.setattr("app.tasks.update_eta_task.delay", lambda *a, **k: None)

    class _NoopGeofenceMonitor:
        def process_ping(self, db, target):
            return None

    orig_close = sqlite_db.close
    monkeypatch.setattr(sqlite_db, "close", lambda: None)
    monkeypatch.setattr("app.database.SessionLocal", lambda: sqlite_db)
    monkeypatch.setattr("app.services.geofence_monitor.GeofenceMonitor", _NoopGeofenceMonitor)

    job = Job(
        tenant_id="tenant-a",
        customer_name="Priya",
        location="Indiranagar",
        issue_description="AC repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="EN_ROUTE",
        site_latitude=12.9716,
        site_longitude=77.6412,
        site_address="Indiranagar, Bengaluru",
    )
    tech = Technician(
        tech_id="tech-1",
        tenant_id="tenant-a",
        technician_name="Arjun",
        technician_skill="HVAC",
        technician_location="MG Road",
    )
    sqlite_db.add_all([job, tech])
    sqlite_db.commit()
    sqlite_db.refresh(job)

    redis.data[f"eta:throttle:{job.id}"] = "1"
    try:
        sqlite_db.add(
            GPSPing(
                id=1,
                technician_id="tech-1",
                tenant_id="tenant-a",
                job_id=str(job.id),
                latitude=12.9500,
                longitude=77.6000,
                timestamp=now - timedelta(seconds=30),
            )
        )
        sqlite_db.commit()
    finally:
        monkeypatch.setattr(sqlite_db, "close", orig_close)

    eta_svc = ETAService(sqlite_db, redis, GoogleMapsClient(redis, tenant_id="tenant-a"))

    class _Resp:
        status = 200

        async def json(self):
            return {
                "status": "OK",
                "rows": [
                    {
                        "elements": [
                            {
                                "status": "OK",
                                "distance": {"value": 6000},
                                "duration": {"value": 720},
                                "duration_in_traffic": {"value": 840},
                            }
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

    with patch("aiohttp.ClientSession", _Sess):
        tt = _run_sync(
            eta_svc.calculate_travel_time(
                technician_id="tech-1",
                job_id=job.id,
                tenant_id="tenant-a",
                correlation_id="corr-eta-tt-1",
            )
        )
    assert tt["status"] == "CALCULATED"
    assert tt["duration_unit"] == "minutes"
    assert tt["duration_minutes"] == 14.0
    assert tt["traffic_delay_minutes"] == 2.0
    assert tt["distance_km"] == 6.0
    assert tt["tenant_id"] == "tenant-a"
    assert tt["correlation_id"] == "corr-eta-tt-1"
    assert tt["fallback_used"] is False

    # Cross-tenant access blocked with 403
    with pytest.raises(HTTPException) as cross_exc:
        _run_sync(
            eta_svc.calculate_travel_time(
                technician_id="tech-1",
                job_id=job.id,
                tenant_id="tenant-b",
                correlation_id="corr-eta-cross",
            )
        )
    assert cross_exc.value.status_code == 403

    # GoogleMapsAPIException triggers FallbackETAService inside ETAService cleanly
    redis_fb = _DummyRedis()
    eta_fb_svc = ETAService(sqlite_db, redis_fb, GoogleMapsClient(redis_fb, tenant_id="tenant-a", max_retries=1))

    class _TimeoutSess:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            raise asyncio.TimeoutError("upstream timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    with patch("aiohttp.ClientSession", _TimeoutSess):
        fb_tt = _run_sync(
            eta_fb_svc.calculate_travel_time(
                technician_id="tech-1",
                job_id=job.id,
                tenant_id="tenant-a",
                allow_fallback=True,
                correlation_id="corr-eta-fb-1",
            )
        )
    assert fb_tt["status"] == "CALCULATED"
    assert fb_tt["duration_unit"] == "minutes"
    assert fb_tt["fallback_used"] is True
    assert fb_tt["fallback_reason"] == "maps_timeout"
    assert redis_fb.data.get("metrics:fallback_eta_total:timeout") == "1"
