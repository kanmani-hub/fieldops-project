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
    TrafficBasedETARequest,
    get_gps_traffic_eta_config_route,
    get_gps_traffic_eta_status_route,
    post_gps_traffic_eta_route,
)
from app.services import eta_service as eta_mod  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.eta_service import ETAService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_TRAFFIC_ETA_CONFIG,
    VALID_TRAFFIC_MODELS,
    AddTrafficBasedETA,
    Add_traffic_based_eta,
    GoogleMapsClient,
    MapsAPIException,
    add_traffic_based_eta,
    get_traffic_eta_config,
    get_traffic_eta_status,
    validate_traffic_model,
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


def _make_fake_session_factory(captured_params: list[dict], response_payload: dict | Exception):
    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self):
            if isinstance(response_payload, Exception):
                raise response_payload
            return response_payload

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None):
            captured_params.append({"url": url, "params": dict(params or {})})
            if isinstance(response_payload, Exception):
                raise response_payload
            return _FakeResp()

    return _FakeSession


def _insert_job_tech_ping(
    sqlite_db,
    redis,
    *,
    job_id=501,
    tech_id="tech-501",
    tenant_id="tenant-a",
    tech_tenant_id="tenant-a",
    ping_age_seconds=30,
):
    tech = Technician(
        tech_id=tech_id,
        tenant_id=tech_tenant_id,
        technician_name="Arjun Tech",
        technician_skill="HVAC",
        technician_location="MG Road",
    )
    job = Job(
        id=job_id,
        tenant_id=tenant_id,
        customer_name="Customer Alpha",
        location="MG Road",
        issue_description="AC inspection",
        priority="HIGH",
        service_type="AC Repair",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="EN_ROUTE",
        site_latitude=12.9716,
        site_longitude=77.5946,
        site_address="MG Road, Bengaluru",
    )
    sqlite_db.add(tech)
    sqlite_db.add(job)
    sqlite_db.commit()

    class _NoopGeofenceMonitor:
        def process_ping(self, db, target):
            return None

    orig_close = sqlite_db.close
    sqlite_db.close = lambda: None
    redis.data[f"eta:throttle:{job_id}"] = "1"
    try:
        with (
            patch("app.redis_client.get_redis_client", return_value=redis),
            patch("app.tasks.update_eta_task.delay", return_value=None),
            patch("app.database.SessionLocal", return_value=sqlite_db),
            patch("app.services.geofence_monitor.GeofenceMonitor", _NoopGeofenceMonitor),
        ):
            ping = GPSPing(
                id=job_id,
                technician_id=tech_id,
                tenant_id=tech_tenant_id,
                job_id=str(job_id),
                latitude=12.9352,
                longitude=77.6245,
                timestamp=datetime.now(timezone.utc) - timedelta(seconds=ping_age_seconds),
            )
            sqlite_db.add(ping)
            sqlite_db.commit()
    finally:
        sqlite_db.close = orig_close
    return job, tech, ping


def test_traffic_eta_canonical_contract_and_exports():
    expected = {
        "status": "CALCULATED",
        "eta_source": "traffic_aware_route",
        "fallback": "FallbackETAService",
    }
    assert DEFAULT_TRAFFIC_ETA_CONFIG == expected
    assert get_traffic_eta_status() == expected
    assert add_traffic_based_eta() == expected
    assert AddTrafficBasedETA() == expected
    assert Add_traffic_based_eta() == expected
    assert VALID_TRAFFIC_MODELS == frozenset({"best_guess", "pessimistic", "optimistic"})

    cfg = get_traffic_eta_config(
        env={"GOOGLE_MAPS_API_KEY": "AIzaSecretTestKey987654321"},
        tenant_id="tenant-a",
        correlation_id="corr-cfg-1",
    )
    assert cfg["status"] == "CALCULATED"
    assert cfg["eta_source"] == "traffic_aware_route"
    assert cfg["fallback"] == "FallbackETAService"
    assert cfg["traffic_aware"] is True
    assert cfg["default_traffic_model"] == "best_guess"
    assert cfg["default_departure_time"] == "now"
    assert "pessimistic" in cfg["supported_traffic_models"]
    assert "AIzaSecretTestKey987654321" not in str(cfg)


def test_validate_traffic_model_and_coordinates():
    assert validate_traffic_model(None) == "best_guess"
    assert validate_traffic_model(" PESSIMISTIC ") == "pessimistic"
    assert validate_traffic_model("optimistic") == "optimistic"

    with pytest.raises(MapsAPIException) as exc_info:
        validate_traffic_model("heavy_magic")
    assert exc_info.value.status_code == "INVALID_REQUEST"

    client = GoogleMapsClient(_DummyRedis())
    with pytest.raises(MapsAPIException) as bad_coords:
        _run_sync(
            client.calculate_traffic_based_eta(
                {"lat": 120.0, "lng": 77.5},
                {"lat": 12.97, "lng": 77.59},
            )
        )
    assert bad_coords.value.status_code == "INVALID_REQUEST"


def test_google_maps_traffic_based_eta_calculates_eta_delay_and_caches(monkeypatch):
    redis = _DummyRedis()
    captured_params = []
    payload = {
        "status": "OK",
        "rows": [
            {
                "elements": [
                    {
                        "status": "OK",
                        "distance": {"value": 8500},
                        "duration": {"value": 900},
                        "duration_in_traffic": {"value": 1380},
                    }
                ]
            }
        ],
    }
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaTrafficTestKey1234567")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(captured_params, payload),
    )

    client = GoogleMapsClient(redis, tenant_id="tenant-a", entity_id="job-88", correlation_id="corr-eta-1")
    before = datetime.now(timezone.utc)
    res = _run_sync(
        client.calculate_traffic_based_eta(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            traffic_model="pessimistic",
            departure_time="now",
        )
    )
    after = datetime.now(timezone.utc)

    assert len(captured_params) == 1
    assert captured_params[0]["params"]["traffic_model"] == "pessimistic"
    assert captured_params[0]["params"]["departure_time"] == "now"

    assert res["status"] == "CALCULATED"
    assert res["eta_source"] == "traffic_aware_route"
    assert res["fallback"] == "FallbackETAService"
    assert res["traffic_aware"] is True
    assert res["traffic_model"] == "pessimistic"
    assert res["duration_minutes"] == 23.0
    assert res["base_duration_minutes"] == 15.0
    assert res["traffic_delay_seconds"] == 480
    assert res["traffic_delay_minutes"] == 8.0
    assert res["fallback_used"] is False
    assert res["tenant_id"] == "tenant-a"
    assert res["entity_id"] == "job-88"
    assert res["correlation_id"] == "corr-eta-1"

    eta_dt = datetime.fromisoformat(res["eta"].replace("Z", "+00:00"))
    assert before + timedelta(seconds=1375) <= eta_dt <= after + timedelta(seconds=1385)

    # Cached hit for same traffic_model
    cached_res = _run_sync(
        client.calculate_traffic_based_eta(
            {"lat": 12.9352, "lng": 77.6245},
            {"lat": 12.9716, "lng": 77.5946},
            traffic_model="pessimistic",
        )
    )
    assert len(captured_params) == 1
    assert cached_res["cached"] is True
    assert cached_res["eta_source"] == "traffic_aware_route"


def test_google_maps_traffic_based_eta_falls_back_safely_without_leaking_secrets(monkeypatch, caplog):
    redis = _DummyRedis()
    secret = "AIzaVerySecretMapsKey998877"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory([], asyncio.TimeoutError(f"timeout reaching ?key={secret}")),
    )

    client = GoogleMapsClient(
        redis,
        max_retries=1,
        tenant_id="tenant-b",
        entity_id="job-99",
        correlation_id="corr-fb-1",
    )
    with caplog.at_level(logging.WARNING):
        fb_res = _run_sync(
            client.calculate_traffic_based_eta(
                (12.9352, 77.6245),
                (12.9716, 77.5946),
                traffic_model="optimistic",
            )
        )

    assert fb_res["status"] == "CALCULATED"
    assert fb_res["eta_source"] == "FallbackETAService"
    assert fb_res["fallback"] == "FallbackETAService"
    assert fb_res["fallback_used"] is True
    assert fb_res["traffic_aware"] is False
    assert fb_res["traffic_delay_seconds"] == 0
    assert fb_res["duration_minutes"] > 0
    assert fb_res["calculation_state"] == "estimated"
    assert fb_res["fallback_reason"] == "maps_timeout"
    assert fb_res["tenant_id"] == "tenant-b"
    assert fb_res["correlation_id"] == "corr-fb-1"
    assert secret not in str(fb_res)
    assert secret not in caplog.text

    with pytest.raises(MapsAPIException) as no_fb_exc:
        _run_sync(
            client.calculate_traffic_based_eta(
                (12.9352, 77.6245),
                (12.9716, 77.5946),
                allow_fallback=False,
            )
        )
    assert no_fb_exc.value.status_code == "maps_timeout"
    assert secret not in str(no_fb_exc.value)


def test_eta_service_traffic_based_eta_job_success_fallback_and_tenant_isolation(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    _insert_job_tech_ping(sqlite_db, redis, job_id=601, tech_id="tech-601", tenant_id="tenant-a", tech_tenant_id="tenant-a")

    captured_params = []
    payload = {
        "status": "OK",
        "rows": [
            {
                "elements": [
                    {
                        "status": "OK",
                        "distance": {"value": 5200},
                        "duration": {"value": 600},
                        "duration_in_traffic": {"value": 840},
                    }
                ]
            }
        ],
    }
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaServiceKey601")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(captured_params, payload),
    )

    gmaps_client = GoogleMapsClient(redis, tenant_id="tenant-a")
    service = ETAService(sqlite_db, redis, maps_client=gmaps_client)

    result = _run_sync(
        service.calculate_traffic_based_eta(
            technician_id="tech-601",
            job_id=601,
            traffic_model="pessimistic",
            tenant_id="tenant-a",
            correlation_id="corr-svc-1",
        )
    )
    assert result["status"] == "CALCULATED"
    assert result["eta_source"] == "traffic_aware_route"
    assert result["fallback"] == "FallbackETAService"
    assert result["traffic_delay_seconds"] == 240
    assert result["traffic_delay_minutes"] == 4.0
    assert result["traffic_aware"] is True
    assert result["traffic_model"] == "pessimistic"
    assert result["duration_minutes"] == 14.0
    assert result["fallback_used"] is False
    assert result["tenant_id"] == "tenant-a"
    assert result["correlation_id"] == "corr-svc-1"
    assert captured_params[0]["params"]["traffic_model"] == "pessimistic"

    # Cross-tenant denied
    with pytest.raises(HTTPException) as forbidden_exc:
        _run_sync(
            service.calculate_traffic_based_eta(
                technician_id="tech-601",
                job_id=601,
                tenant_id="tenant-other",
            )
        )
    assert forbidden_exc.value.status_code == 403

    # Provider failure triggers FallbackETAService cleanly without corrupting Job state
    redis_fb = _DummyRedis()
    _insert_job_tech_ping(sqlite_db, redis_fb, job_id=602, tech_id="tech-602", tenant_id="tenant-a", tech_tenant_id="tenant-a")
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    fb_client = GoogleMapsClient(redis_fb, tenant_id="tenant-a")
    fb_service = ETAService(sqlite_db, redis_fb, maps_client=fb_client)

    fb_result = _run_sync(
        fb_service.calculate_traffic_based_eta(
            technician_id="tech-602",
            job_id=602,
            tenant_id="tenant-a",
            correlation_id="corr-svc-fb",
        )
    )
    assert fb_result["status"] == "CALCULATED"
    assert fb_result["eta_source"] == "FallbackETAService"
    assert fb_result["fallback"] == "FallbackETAService"
    assert fb_result["fallback_used"] is True
    assert fb_result["fallback_reason"] == "maps_unavailable"
    assert fb_result["duration_minutes"] > 0

    job_after = sqlite_db.query(Job).filter(Job.id == 602).first()
    assert job_after.status == "EN_ROUTE"

    with pytest.raises(HTTPException) as no_fb_http:
        _run_sync(
            fb_service.calculate_traffic_based_eta(
                technician_id="tech-602",
                job_id=602,
                tenant_id="tenant-a",
                allow_fallback=False,
            )
        )
    assert no_fb_http.value.status_code == 503


def test_gps_traffic_eta_routes_status_config_post_and_auth(sqlite_db, monkeypatch):
    status_res = get_gps_traffic_eta_status_route(authorization="Bearer valid")
    assert status_res == DEFAULT_TRAFFIC_ETA_CONFIG

    user = _user("tenant-a")
    cfg_res = get_gps_traffic_eta_config_route(
        correlation_id="corr-rt-cfg",
        x_tenant_id="tenant-a",
        current_user=user,
    )
    assert cfg_res["eta_source"] == "traffic_aware_route"
    assert cfg_res["fallback"] == "FallbackETAService"

    with pytest.raises(HTTPException) as bad_tenant:
        get_gps_traffic_eta_config_route(
            correlation_id="corr-rt-bad",
            x_tenant_id="tenant-b",
            current_user=user,
        )
    assert bad_tenant.value.status_code == 403

    redis = _DummyRedis()
    _insert_job_tech_ping(sqlite_db, redis, job_id=701, tech_id="tech-701", tenant_id="tenant-a", tech_tenant_id="tenant-a")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaRouteKey701")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(
            [],
            {
                "status": "OK",
                "rows": [
                    {
                        "elements": [
                            {
                                "status": "OK",
                                "distance": {"value": 4000},
                                "duration": {"value": 420},
                                "duration_in_traffic": {"value": 660},
                            }
                        ]
                    }
                ],
            },
        ),
    )

    job_req = TrafficBasedETARequest(technician_id="tech-701", job_id=701, traffic_model="best_guess")
    job_eta = _run_sync(
        post_gps_traffic_eta_route(
            job_req,
            correlation_id="corr-rt-job",
            x_tenant_id="tenant-a",
            current_user=user,
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert job_eta["status"] == "CALCULATED"
    assert job_eta["eta_source"] == "traffic_aware_route"
    assert job_eta["fallback"] == "FallbackETAService"
    assert job_eta["traffic_delay_seconds"] == 240
    assert job_eta["correlation_id"] == "corr-rt-job"

    coord_req = TrafficBasedETARequest(
        origin_lat=12.9352,
        origin_lng=77.6245,
        dest_lat=12.9716,
        dest_lng=77.5946,
        traffic_model="optimistic",
    )
    coord_eta = _run_sync(
        post_gps_traffic_eta_route(
            coord_req,
            correlation_id="corr-rt-coord",
            x_tenant_id="tenant-a",
            current_user=user,
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert coord_eta["status"] == "CALCULATED"
    assert coord_eta["traffic_model"] == "optimistic"
    assert coord_eta["correlation_id"] == "corr-rt-coord"

    bad_model_req = TrafficBasedETARequest(
        origin_lat=12.9352,
        origin_lng=77.6245,
        dest_lat=12.9716,
        dest_lng=77.5946,
        traffic_model="invalid_mode",
    )
    with pytest.raises(HTTPException) as bad_model_exc:
        _run_sync(
            post_gps_traffic_eta_route(
                bad_model_req,
                correlation_id="corr-rt-422",
                x_tenant_id="tenant-a",
                current_user=user,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert bad_model_exc.value.status_code == 422

    empty_req = TrafficBasedETARequest()
    with pytest.raises(HTTPException) as empty_exc:
        _run_sync(
            post_gps_traffic_eta_route(
                empty_req,
                correlation_id="corr-rt-empty",
                x_tenant_id="tenant-a",
                current_user=user,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert empty_exc.value.status_code == 422
