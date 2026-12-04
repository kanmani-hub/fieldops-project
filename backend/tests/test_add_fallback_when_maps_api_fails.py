import asyncio
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import GPSPing, Job, Technician  # noqa: E402
from app.services import eta_service as eta_mod  # noqa: E402
from app.services import fallback_eta_service as fb_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.eta_service import ETAService  # noqa: E402
from app.services.fallback_eta_service import (  # noqa: E402
    DEFAULT_MAPS_FALLBACK_CONFIG,
    AddFallbackWhenMapsAPIFails,
    Add_fallback_when_maps_api_fails,
    FallbackETAService,
    add_fallback_when_maps_api_fails,
    get_maps_fallback_config,
    get_maps_fallback_status,
)
from app.services.google_maps_client import (  # noqa: E402
    GoogleMapsClient,
    MapsAPIException,
    get_distance_cache_key,
    get_route_cache_key,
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


def _make_failing_session_factory(exc_or_status):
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
            if isinstance(exc_or_status, Exception):
                raise exc_or_status
            return _FakeResp(exc_or_status[0], exc_or_status[1])

    return _FakeSession


def test_maps_fallback_canonical_contract_and_exports():
    expected = {
        "status": "FALLBACK_ENABLED",
        "distance_fallback": "haversine",
        "eta_fallback": "FallbackETAService",
        "confidence": "LOW",
    }
    assert DEFAULT_MAPS_FALLBACK_CONFIG == expected
    assert get_maps_fallback_status() == expected
    assert add_fallback_when_maps_api_fails() == expected
    assert AddFallbackWhenMapsAPIFails() == expected
    assert Add_fallback_when_maps_api_fails() == expected
    assert gmaps_mod.DEFAULT_MAPS_FALLBACK_CONFIG == expected
    assert eta_mod.DEFAULT_MAPS_FALLBACK_CONFIG == expected

    cfg = get_maps_fallback_config(tenant_id="tenant-a", correlation_id="corr-fb-cfg")
    assert cfg["status"] == "FALLBACK_ENABLED"
    assert cfg["provider_verified"] is False
    assert cfg["traffic_aware"] is False
    assert "circuit_breaker_open" in cfg["triggers"]
    assert "rate_limit_exceeded" in cfg["triggers"]

    direct_fb = add_fallback_when_maps_api_fails(
        origin=(12.9352, 77.6245),
        destination=(12.9716, 77.5946),
        reason="timeout ?key=AIzaShouldBeRedacted1234",
        tenant_id="tenant-a",
        entity_id="job-fb-1",
        correlation_id="corr-fb-direct",
    )
    assert direct_fb["status"] == "FALLBACK_ENABLED"
    assert direct_fb["confidence"] == "LOW"
    assert direct_fb["provider_verified"] is False
    assert direct_fb["traffic_aware"] is False
    assert direct_fb["fallback_used"] is True
    assert "AIzaShouldBeRedacted1234" not in str(direct_fb)


def test_distance_and_traffic_eta_fall_back_on_circuit_breaker_and_rate_limit(monkeypatch):
    redis = _DummyRedis()
    secret = "AIzaSecretFallbackKey001"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_RATE_LIMIT", "1")
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")

    # 1. Open circuit breaker -> Haversine distance + FallbackETAService ETA without upstream HTTP call
    redis.setex("cb:state:gmaps", 60, "OPEN")
    client = GoogleMapsClient(redis, tenant_id="tenant-a", entity_id="job-10", correlation_id="corr-cb-1")

    dist_res = _run_sync(
        client.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
        )
    )
    assert dist_res["source"] == "haversine"
    assert dist_res["distance_fallback"] == "haversine"
    assert dist_res["fallback_used"] is True
    assert dist_res["confidence"] == "LOW"
    assert dist_res["provider_verified"] is False
    assert dist_res["traffic_aware"] is False
    assert dist_res["fallback_reason"] == "circuit_breaker_open"

    # Fallback must NEVER pollute live distance cache
    assert redis.get(get_distance_cache_key(12.9352, 77.6245, 12.9716, 77.5946)) is None

    eta_res = _run_sync(
        client.calculate_traffic_based_eta(
            (12.9352, 77.6245),
            (12.9716, 77.5946),
        )
    )
    assert eta_res["eta_source"] == "FallbackETAService"
    assert eta_res["eta_fallback"] == "FallbackETAService"
    assert eta_res["distance_fallback"] == "haversine"
    assert eta_res["confidence"] == "LOW"
    assert eta_res["provider_verified"] is False
    assert eta_res["traffic_aware"] is False
    assert eta_res["fallback_used"] is True
    assert eta_res["fallback_reason"] == "maps_unavailable"
    assert redis.get(get_route_cache_key(12.9352, 77.6245, 12.9716, 77.5946)) is None

    # 2. Close circuit breaker and exhaust local rate limiter -> rate limit fallback
    redis.delete("cb:state:gmaps")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_failing_session_factory((429, {"status": "OVER_QUERY_LIMIT"})),
    )
    # First call hits 429 and opens local limiter budget=1
    rl_dist_1 = _run_sync(
        client.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
        )
    )
    assert rl_dist_1["fallback_used"] is True
    assert rl_dist_1["confidence"] == "LOW"
    assert rl_dist_1["provider_verified"] is False

    # Second call hits local rate_limiter rejection immediately -> rate_limited
    rl_dist_2 = _run_sync(
        client.calculate_distance_with_metadata(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
        )
    )
    assert rl_dist_2["fallback_reason"] == "rate_limited"
    assert rl_dist_2["confidence"] == "LOW"
    assert rl_dist_2["provider_verified"] is False
    assert secret not in str(rl_dist_2)


def test_eta_service_fallback_marks_low_confidence_respects_tenant_and_no_fake_traffic(
    sqlite_db, monkeypatch, caplog
):
    redis = _DummyRedis()
    secret = "AIzaEtaServiceSecret999"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_failing_session_factory(asyncio.TimeoutError(f"gateway timeout ?key={secret}")),
    )

    tech = Technician(
        technician_id=91,
        tech_id="tech-fb-91",
        tenant_id="tenant-a",
        technician_name="Fallback Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        technician_status="AVAILABLE",
    )
    job = Job(
        id=951,
        tenant_id="tenant-a",
        customer_name="Hidden Customer",
        location="MG Road",
        issue_description="Repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="EN_ROUTE",
        site_latitude=12.9716,
        site_longitude=77.5946,
        site_address="MG Road, Bengaluru",
    )
    sqlite_db.add_all([tech, job])
    sqlite_db.commit()

    class _NoopGeofenceMonitor:
        def process_ping(self, db, target):
            return None

    orig_close = sqlite_db.close
    sqlite_db.close = lambda: None
    redis.data["eta:throttle:951"] = "1"
    try:
        with (
            patch("app.redis_client.get_redis_client", return_value=redis),
            patch("app.tasks.update_eta_task.delay", return_value=None),
            patch("app.database.SessionLocal", return_value=sqlite_db),
            patch("app.services.geofence_monitor.GeofenceMonitor", _NoopGeofenceMonitor),
        ):
            sqlite_db.add(
                GPSPing(
                    id=951,
                    technician_id="tech-fb-91",
                    tenant_id="tenant-a",
                    job_id="951",
                    latitude=12.9352,
                    longitude=77.6245,
                    timestamp=datetime.now(timezone.utc) - timedelta(seconds=20),
                )
            )
            sqlite_db.commit()
    finally:
        sqlite_db.close = orig_close

    service = ETAService(sqlite_db, redis, GoogleMapsClient(redis, tenant_id="tenant-a"))
    with caplog.at_level(logging.WARNING):
        eta_res = _run_sync(
            service.calculate_traffic_based_eta(
                technician_id="tech-fb-91",
                job_id=951,
                tenant_id="tenant-a",
                allow_fallback=True,
                correlation_id="corr-fb-svc-1",
            )
        )

    assert eta_res["status"] == "CALCULATED"
    assert eta_res["eta_source"] == "FallbackETAService"
    assert eta_res["fallback_used"] is True
    assert eta_res["confidence"] == "LOW"
    assert eta_res["provider_verified"] is False
    assert eta_res["traffic_aware"] is False
    assert eta_res["traffic_delay_seconds"] == 0
    assert eta_res["fallback_reason"] == "maps_timeout"
    assert eta_res["tenant_id"] == "tenant-a"
    assert eta_res["correlation_id"] == "corr-fb-svc-1"
    assert secret not in str(eta_res)
    assert secret not in caplog.text

    # Job durable state remains untouched
    sqlite_db.expire_all()
    assert sqlite_db.query(Job).filter(Job.id == 951).first().status == "EN_ROUTE"

    # Cross-tenant rejected (403)
    with pytest.raises(HTTPException) as forbidden_exc:
        _run_sync(
            service.calculate_traffic_based_eta(
                technician_id="tech-fb-91",
                job_id=951,
                tenant_id="tenant-b",
            )
        )
    assert forbidden_exc.value.status_code == 403

    # Strict allow_fallback=False fails bounded with HTTP 503
    with pytest.raises(HTTPException) as no_fb_exc:
        _run_sync(
            service.calculate_traffic_based_eta(
                technician_id="tech-fb-91",
                job_id=951,
                tenant_id="tenant-a",
                allow_fallback=False,
            )
        )
    assert no_fb_exc.value.status_code == 503


def test_invalid_inputs_fail_loudly_without_silent_fallback():
    with pytest.raises(ValueError):
        FallbackETAService().calculate_haversine_distance(95.0, 77.5, 12.9, 77.6)

    with pytest.raises(ValueError):
        FallbackETAService().calculate_haversine_distance(float("nan"), 77.5, 12.9, 77.6)

    client = GoogleMapsClient(_DummyRedis())
    with pytest.raises(MapsAPIException) as bad_req:
        _run_sync(
            client.calculate_distance_with_metadata(
                {"lat": "bad", "lng": 77.5},
                {"lat": 12.9, "lng": 77.6},
            )
        )
    assert bad_req.value.status_code == "INVALID_REQUEST"
