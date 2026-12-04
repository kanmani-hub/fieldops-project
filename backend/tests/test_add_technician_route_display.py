import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import GPSPing, Job, Technician  # noqa: E402
from app.routes.gps import (  # noqa: E402
    get_gps_route_display_config_route,
    get_gps_route_display_status_route,
    get_gps_technician_route_display_route,
)
from app.routes.tracking import (  # noqa: E402
    build_route_display_ws_event,
    get_tracking_route_display_config_route,
    get_tracking_route_display_status_route,
    get_tracking_technician_route_display_route,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.eta_service import ETAService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG,
    AddTechnicianRouteDisplay,
    Add_technician_route_display,
    GoogleMapsClient,
    MapsAPIException,
    add_technician_route_display,
    get_technician_route_display_config,
    get_technician_route_display_status,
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


def _user(tenant_id="tenant-a", user_id="disp-1", role="dispatcher"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id, role=SimpleNamespace(value=role))


def _make_fake_session_factory(response_payload: dict | Exception):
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
            if isinstance(response_payload, Exception):
                raise response_payload
            return _FakeResp()

    return _FakeSession


def _seed_route_display_entities(
    sqlite_db,
    redis,
    *,
    job_id=801,
    technician_pk=801,
    tech_id="tech-801",
    tenant_id="tenant-a",
    customer_id="cust-801",
    ping_age_seconds=25,
    site_lat=12.9716,
    site_lng=77.5946,
    job_status="EN_ROUTE",
):
    tech = Technician(
        technician_id=technician_pk,
        tech_id=tech_id,
        tenant_id=tenant_id,
        technician_name="Arjun Tech",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        technician_status="AVAILABLE",
        latitude=12.9352,
        longitude=77.6245,
    )
    job = Job(
        id=job_id,
        tenant_id=tenant_id,
        customer_id=customer_id,
        customer_name="Hidden Customer Name",
        customer_email="hidden@example.com",
        location="MG Road, Bengaluru",
        issue_description="AC repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status=job_status,
        assigned_technician_id=technician_pk,
        site_latitude=site_lat,
        site_longitude=site_lng,
        site_address="MG Road, Bengaluru",
    )
    sqlite_db.add_all([tech, job])
    sqlite_db.commit()

    if ping_age_seconds is not None:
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
                    tenant_id=tenant_id,
                    job_id=str(job_id),
                    latitude=12.9352,
                    longitude=77.6245,
                    timestamp=datetime.now(timezone.utc) - timedelta(seconds=ping_age_seconds),
                )
                sqlite_db.add(ping)
                sqlite_db.commit()
        finally:
            sqlite_db.close = orig_close

    return tech, job


def test_technician_route_display_canonical_contract_and_config():
    expected = {
        "status": "AVAILABLE",
        "ui_data": [
            "current_location",
            "job_site",
            "eta",
            "route_status",
        ],
    }
    assert DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG == expected
    assert get_technician_route_display_status() == expected
    assert add_technician_route_display() == expected
    assert AddTechnicianRouteDisplay() == expected
    assert Add_technician_route_display() == expected

    secret = "AIzaRouteDisplayConfigSecret001"
    cfg = get_technician_route_display_config(
        env={"GOOGLE_MAPS_API_KEY": secret},
        tenant_id="tenant-a",
        correlation_id="corr-rd-cfg",
    )
    assert cfg["status"] == "AVAILABLE"
    assert cfg["ui_data"] == expected["ui_data"]
    assert cfg["exposes_degraded_state"] is True
    assert cfg["requires_authorization"] is True
    assert secret not in str(cfg)


def test_technician_route_display_success_and_ws_formatter(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    _seed_route_display_entities(sqlite_db, redis, job_id=801, technician_pk=801, tech_id="tech-801")

    secret = "AIzaLiveRouteDisplayKey801"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(
            {
                "status": "OK",
                "rows": [
                    {
                        "elements": [
                            {
                                "status": "OK",
                                "distance": {"value": 6400},
                                "duration": {"value": 720},
                                "duration_in_traffic": {"value": 960},
                            }
                        ]
                    }
                ],
            }
        ),
    )

    res = _run_sync(
        get_tracking_technician_route_display_route(
            technician_id="tech-801",
            job_id=801,
            traffic_model="best_guess",
            allow_fallback=True,
            correlation_id="corr-rd-ok",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a", "disp-1", "dispatcher"),
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert res["status"] == "AVAILABLE"
    assert res["ui_data"] == ["current_location", "job_site", "eta", "route_status"]
    assert res["current_location"]["latitude"] == pytest.approx(12.9352)
    assert res["current_location"]["stale"] is False
    assert res["job_site"]["job_id"] == 801
    assert res["job_site"]["latitude"] == pytest.approx(12.9716)
    assert res["eta"]["duration_minutes"] == 16.0
    assert res["eta"]["traffic_delay_minutes"] == 4.0
    assert res["route_status"]["state"] == "ON_TRACK"
    assert res["route_status"]["precision"] == "traffic_aware"
    assert res["route_status"]["degraded"] is False
    assert res["route_status"]["fallback_used"] is False
    assert res["tenant_id"] == "tenant-a"
    assert res["correlation_id"] == "corr-rd-ok"

    # No PII or secrets exposed
    serialized = str(res)
    assert "Hidden Customer Name" not in serialized
    assert "hidden@example.com" not in serialized
    assert "+919876543210" not in serialized
    assert secret not in serialized

    ws_evt = build_route_display_ws_event(res)
    assert ws_evt["type"] == "route_display_update"
    assert ws_evt["event"] == "technician.route.updated"
    assert ws_evt["ui_data"] == ["current_location", "job_site", "eta", "route_status"]
    assert ws_evt["route_status"]["degraded"] is False
    assert ws_evt["tenant_id"] == "tenant-a"
    assert ws_evt["correlation_id"] == "corr-rd-ok"


def test_technician_route_display_degraded_fallback_and_stale_gps_visibility(
    sqlite_db, monkeypatch, caplog
):
    redis_fb = _DummyRedis()
    _seed_route_display_entities(sqlite_db, redis_fb, job_id=802, technician_pk=802, tech_id="tech-802")

    secret = "AIzaTimeoutRouteSecret802"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_fake_session_factory(asyncio.TimeoutError(f"timeout ?key={secret}")),
    )

    with caplog.at_level(logging.WARNING):
        degraded_res = _run_sync(
            get_gps_technician_route_display_route(
                technician_id="tech-802",
                job_id=802,
                allow_fallback=True,
                correlation_id="corr-rd-deg",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a", "disp-1", "dispatcher"),
                db=sqlite_db,
                redis_client=redis_fb,
            )
        )

    assert degraded_res["status"] == "AVAILABLE"
    assert degraded_res["route_status"]["state"] == "DEGRADED_FALLBACK"
    assert degraded_res["route_status"]["precision"] == "estimated_haversine"
    assert degraded_res["route_status"]["degraded"] is True
    assert degraded_res["route_status"]["fallback_used"] is True
    assert degraded_res["route_status"]["fallback_reason"] == "maps_timeout"
    assert degraded_res["eta"]["duration_minutes"] > 0
    assert int(redis_fb.get("metrics:route_display_degraded_total")) == 1
    assert secret not in str(degraded_res)
    assert secret not in caplog.text

    # Disabling fallback raises bounded HTTP 503 on route boundary
    with pytest.raises(HTTPException) as strict_exc:
        _run_sync(
            get_tracking_technician_route_display_route(
                technician_id="tech-802",
                job_id=802,
                allow_fallback=False,
                correlation_id="corr-rd-503",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a", "disp-1", "dispatcher"),
                db=sqlite_db,
                redis_client=redis_fb,
            )
        )
    assert strict_exc.value.status_code == 503

    # Stale GPS surfaces explicit degraded state instead of fake ETA precision
    redis_stale = _DummyRedis()
    _seed_route_display_entities(
        sqlite_db,
        redis_stale,
        job_id=803,
        technician_pk=803,
        tech_id="tech-803",
        ping_age_seconds=900,
    )
    stale_res = _run_sync(
        get_tracking_technician_route_display_route(
            technician_id="tech-803",
            job_id=803,
            correlation_id="corr-rd-stale",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a", "disp-1", "dispatcher"),
            db=sqlite_db,
            redis_client=redis_stale,
        )
    )
    assert stale_res["current_location"]["stale"] is True
    assert stale_res["eta"] is None
    assert stale_res["route_status"]["state"] == "GPS_STALE"
    assert stale_res["route_status"]["precision"] == "unavailable"
    assert stale_res["route_status"]["degraded"] is True
    assert stale_res["route_status"]["fallback_reason"] == "gps_stale"


def test_technician_route_display_authorization_and_tenant_isolation(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    _seed_route_display_entities(
        sqlite_db,
        redis,
        job_id=804,
        technician_pk=804,
        tech_id="tech-804",
        tenant_id="tenant-a",
        customer_id="cust-804",
    )
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)

    assert get_tracking_route_display_status_route(current_user=_user("tenant-a")) == DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG
    assert get_gps_route_display_status_route(authorization="Bearer valid") == DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG

    cfg = get_tracking_route_display_config_route(
        correlation_id="corr-rd-cfg-rt",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )
    assert cfg["status"] == "AVAILABLE"

    cfg_gps = get_gps_route_display_config_route(
        correlation_id="corr-rd-cfg-gps",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )
    assert cfg_gps["status"] == "AVAILABLE"

    # Cross-tenant denied
    with pytest.raises(HTTPException) as cross_tenant:
        _run_sync(
            get_tracking_technician_route_display_route(
                technician_id="tech-804",
                job_id=804,
                x_tenant_id="tenant-b",
                current_user=_user("tenant-a"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert cross_tenant.value.status_code == 403

    # Technician viewing OTHER technician's route denied (403)
    with pytest.raises(HTTPException) as other_tech:
        _run_sync(
            get_tracking_technician_route_display_route(
                technician_id="tech-804",
                job_id=804,
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a", "tech-other", "technician"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert other_tech.value.status_code == 403

    # Technician viewing OWN route allowed
    own_res = _run_sync(
        get_tracking_technician_route_display_route(
            technician_id="tech-804",
            job_id=804,
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a", "tech-804", "technician"),
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert own_res["status"] == "AVAILABLE"

    # Customer authorized ONLY for their own job
    cust_ok = _run_sync(
        get_tracking_technician_route_display_route(
            technician_id="tech-804",
            job_id=804,
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a", "cust-804", "customer"),
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert cust_ok["job_id"] == 804

    with pytest.raises(HTTPException) as other_cust:
        _run_sync(
            get_tracking_technician_route_display_route(
                technician_id="tech-804",
                job_id=804,
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a", "cust-999", "customer"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert other_cust.value.status_code == 403


def test_ws_server_route_display_payload_and_tenant_guard():
    node_exe = shutil.which("node")
    if not node_exe:
        pytest.skip("node executable unavailable")

    script = r"""
const Module = require('module');
const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'express') {
    const appMock = () => ({ use: () => {}, get: () => {}, post: () => {} });
    appMock.json = () => (req, res, next) => next && next();
    return appMock;
  }
  if (request === 'socket.io') {
    const ns = { use: () => {}, on: () => {}, to: () => ({ emit: () => {} }) };
    return { Server: function () { return { of: () => ns, on: () => {} }; } };
  }
  if (request === 'ioredis') {
    return function () {
      return { on: () => {}, subscribe: () => {}, psubscribe: () => {}, disconnect: () => {}, status: 'ready' };
    };
  }
  return origLoad.apply(this, arguments);
};

const {
  buildTechnicianRouteDisplayPayload,
  validateEventTenant,
} = require('./ws-server/server.js');

const degraded = buildTechnicianRouteDisplayPayload({
  tenant_id: 'tenant-a',
  technician_id: 'tech-801',
  job_id: 801,
  correlation_id: 'corr-ws-1',
  current_location: { latitude: 12.9352, longitude: 77.6245 },
  job_site: { job_id: 801, latitude: 12.9716, longitude: 77.5946, address: 'MG Road' },
  eta: { timestamp: '2026-12-04T13:00:00Z', duration_minutes: 18.0 },
  route_status: {
    state: 'DEGRADED_FALLBACK',
    precision: 'estimated_haversine',
    degraded: true,
    fallback_used: true,
    fallback_reason: 'maps_timeout',
  },
});

const cross = validateEventTenant(degraded, 'tenant-b');
console.log(JSON.stringify({ degraded, cross }));
"""
    proc = subprocess.run(
        [node_exe, "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["degraded"]["status"] == "AVAILABLE"
    assert out["degraded"]["ui_data"] == ["current_location", "job_site", "eta", "route_status"]
    assert out["degraded"]["event"] == "technician.route.updated"
    assert out["degraded"]["route_status"]["degraded"] is True
    assert out["degraded"]["route_status"]["precision"] == "estimated_haversine"
    assert out["cross"]["allowed"] is False
    assert out["cross"]["code"] == "CROSS_TENANT_EVENT_BLOCKED"
