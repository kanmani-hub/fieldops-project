import asyncio
import logging
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import schemas  # noqa: E402
from app.models import GPSPing, Job, Technician  # noqa: E402
from app.routes.planning import (  # noqa: E402
    get_planning_multi_job_route_config_route,
    get_planning_multi_job_route_status_route,
    post_planning_multi_job_route_plan_route,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.eta_service import RouteOptimizationService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG,
    AddMultiJobRoutePlanning,
    Add_multi_job_route_planning,
    add_multi_job_route_planning,
    get_multi_job_route_planning_config,
    get_multi_job_route_planning_status,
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


def _user(tenant_id="tenant-a", user_id="planner-1"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id)


def _make_transition_session(legs: dict[tuple[str, str], tuple[int, int, int]] | Exception):
    captured = []

    class _FakeResp:
        status = 200

        def __init__(self, payload):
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

        def get(self, url, params=None):
            captured.append({"url": url, "params": dict(params or {})})
            if isinstance(legs, Exception):
                raise legs
            orig = (params or {}).get("origins", "")
            dest = (params or {}).get("destinations", "")
            dist_m, dur_s, traf_s = legs.get((orig, dest), (3000, 360, 420))
            return _FakeResp(
                {
                    "status": "OK",
                    "rows": [
                        {
                            "elements": [
                                {
                                    "status": "OK",
                                    "distance": {"value": dist_m},
                                    "duration": {"value": dur_s},
                                    "duration_in_traffic": {"value": traf_s},
                                }
                            ]
                        }
                    ],
                }
            )

    return _FakeSession, captured


def _make_job(
    *,
    job_id: int,
    tenant_id: str = "tenant-a",
    priority: str = "MEDIUM",
    status: str = "CREATED",
    lat: float = 12.9716,
    lng: float = 77.5946,
    pref_date: date | None = None,
    pref_time: time | None = None,
    sla_deadline: datetime | None = None,
    assigned_technician_id: int | None = None,
) -> Job:
    return Job(
        id=job_id,
        tenant_id=tenant_id,
        customer_name="Sensitive Customer Name",
        customer_email="pii@example.com",
        location="Bengaluru",
        issue_description="HVAC maintenance",
        priority=priority,
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=pref_date or date(2026, 12, 12),
        preferred_service_time=pref_time,
        status=status,
        site_latitude=lat,
        site_longitude=lng,
        site_address="Address Line",
        sla_deadline=sla_deadline,
        assigned_technician_id=assigned_technician_id,
    )


def _make_tech(
    *,
    technician_id: int = 1,
    tech_id: str = "tech-mj-1",
    tenant_id: str = "tenant-a",
    status: str = "AVAILABLE",
    current_jobs: int = 0,
    max_jobs: int = 5,
    lat: float = 12.9352,
    lng: float = 77.6245,
) -> Technician:
    return Technician(
        technician_id=technician_id,
        tech_id=tech_id,
        tenant_id=tenant_id,
        technician_name="Tech One",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        technician_status=status,
        current_jobs=current_jobs,
        max_jobs=max_jobs,
        latitude=lat,
        longitude=lng,
    )


def test_multi_job_planning_canonical_contract_and_schemas():
    expected = {"status": "PROPOSED", "route": "ordered_job_sequence"}
    assert DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG == expected
    assert get_multi_job_route_planning_status() == expected
    assert add_multi_job_route_planning() == expected
    assert AddMultiJobRoutePlanning() == expected
    assert Add_multi_job_route_planning() == expected

    secret = "AIzaMultiJobSecretKey99"
    cfg = get_multi_job_route_planning_config(
        env={"GOOGLE_MAPS_API_KEY": secret},
        tenant_id="tenant-a",
        correlation_id="corr-mj-cfg",
    )
    assert cfg["status"] == "PROPOSED"
    assert cfg["route"] == "ordered_job_sequence"
    assert cfg["domain_rules_owner"] == "FieldOpsDomainServices"
    assert cfg["mutates_assignments"] is False
    assert secret not in str(cfg)

    with pytest.raises(ValidationError):
        schemas.MultiJobRoutePlanRequest(technician_id="   ", job_ids=[1])

    with pytest.raises(ValidationError):
        schemas.MultiJobRoutePlanRequest(technician_id="tech-1", job_ids=[])


def test_multi_job_route_planning_constraints_transitions_and_determinism(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    now_utc = datetime.now(timezone.utc)
    secret = "AIzaNeverLeakMultiJobKey"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)

    # Consecutive transition distances/times:
    # origin (12.9352,77.6245) -> emergency 903 (12.99,77.58): 12km, 15m
    # emergency 903 -> fixed appt 901 (12.95,77.60): 5km, 10m
    # fixed appt 901 -> urgent SLA 902 (12.96,77.61): 3km, 6m
    # urgent SLA 902 -> routine 904 (12.94,77.62): 4km, 8m
    legs = {
        ("12.9352,77.6245", "12.99,77.58"): (12000, 720, 900),
        ("12.99,77.58", "12.95,77.6"): (5000, 480, 600),
        ("12.95,77.6", "12.96,77.61"): (3000, 300, 360),
        ("12.96,77.61", "12.94,77.62"): (4000, 420, 480),
    }
    fake_sess, _ = _make_transition_session(legs)
    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", fake_sess)

    tech = _make_tech(technician_id=51, tech_id="tech-mj-1", current_jobs=1, max_jobs=5)
    # 901: fixed appointment at 10:00 (LOW priority, closest)
    j_fixed = _make_job(
        job_id=901,
        priority="LOW",
        lat=12.95,
        lng=77.60,
        pref_date=date(2026, 12, 12),
        pref_time=time(10, 0),
    )
    # 902: urgent breached SLA deadline
    j_sla = _make_job(
        job_id=902,
        priority="HIGH",
        lat=12.96,
        lng=77.61,
        sla_deadline=now_utc - timedelta(minutes=10),
    )
    # 903: EMERGENCY job
    j_emg = _make_job(job_id=903, priority="EMERGENCY", lat=12.99, lng=77.58)
    # 904: routine job
    j_routine = _make_job(job_id=904, priority="LOW", lat=12.94, lng=77.62)
    # 905: COMPLETED terminal -> excluded
    j_done = _make_job(job_id=905, status="COMPLETED", lat=12.945, lng=77.62)
    sqlite_db.add_all([tech, j_fixed, j_sla, j_emg, j_routine, j_done])
    sqlite_db.commit()

    req_1 = schemas.MultiJobRoutePlanRequest(
        technician_id="tech-mj-1",
        job_ids=[904, 902, 901, 905, 903],
        traffic_model="pessimistic",
        allow_fallback=True,
    )
    req_2 = schemas.MultiJobRoutePlanRequest(
        technician_id="tech-mj-1",
        job_ids=[901, 903, 905, 904, 902],
        traffic_model="pessimistic",
        allow_fallback=True,
    )

    res_1 = _run_sync(
        post_planning_multi_job_route_plan_route(
            req_1,
            correlation_id="corr-mj-1",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
            db=sqlite_db,
            redis_client=redis,
        )
    )
    res_2 = _run_sync(
        post_planning_multi_job_route_plan_route(
            req_2,
            correlation_id="corr-mj-2",
            x_tenant_id="tenant-a",
            current_user=_user("tenant-a"),
            db=sqlite_db,
            redis_client=redis,
        )
    )

    assert res_1["status"] == "PROPOSED"
    assert res_1["route"] == "ordered_job_sequence"
    assert res_1["proposed_only"] is True
    assert res_1["mutations_applied"] is False
    assert res_1["tenant_id"] == "tenant-a"
    assert res_1["correlation_id"] == "corr-mj-1"

    # Strict deterministic sequence: Emergency (903) -> Fixed Appt (901) -> Urgent SLA (902) -> Routine (904)
    seq_1 = [s["job_id"] for s in res_1["ordered_job_sequence"]]
    seq_2 = [s["job_id"] for s in res_2["ordered_job_sequence"]]
    assert seq_1 == [903, 901, 902, 904]
    assert seq_1 == seq_2

    stops = res_1["ordered_job_sequence"]
    assert stops[0]["transition_from"] == "technician_origin"
    assert stops[0]["transition_distance_km"] == 12.0
    assert stops[0]["transition_duration_minutes"] == 15.0
    assert stops[1]["transition_from"] == "job:903"
    assert stops[1]["is_fixed_appointment"] is True
    assert stops[2]["transition_from"] == "job:901"
    assert stops[2]["sla_breached"] is True
    assert stops[2]["sla_at_risk_after_arrival"] is True
    assert stops[3]["transition_from"] == "job:902"

    # Cumulative transition totals match exact consecutive legs (12+5+3+4=24km, 15+10+6+8=39m)
    assert res_1["total_distance_km"] == 24.0
    assert res_1["total_duration_minutes"] == 39.0
    assert res_1["excluded_jobs"] == [{"job_id": 905, "reason": "terminal_job_status"}]
    assert res_1["rationale"]["emergency_jobs_scheduled"] == 1
    assert res_1["rationale"]["fixed_appointments_scheduled"] == 1
    assert res_1["rationale"]["transitions_computed"] == 4
    assert int(redis.get("metrics:multi_job_planning_total")) == 2

    # Non-mutating check + PII/secret protection
    sqlite_db.expire_all()
    assert sqlite_db.query(Job).filter(Job.id == 903).first().assigned_technician_id is None
    assert sqlite_db.query(Technician).filter(Technician.tech_id == "tech-mj-1").first().current_jobs == 1
    serialized = str(res_1)
    assert "Sensitive Customer Name" not in serialized
    assert "pii@example.com" not in serialized
    assert secret not in serialized


def test_multi_job_route_planning_same_tenant_enforcement_and_auth(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)

    user_a = _user("tenant-a")
    assert get_planning_multi_job_route_status_route(current_user=user_a) == DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG
    cfg = get_planning_multi_job_route_config_route(
        correlation_id="corr-mj-c",
        x_tenant_id="tenant-a",
        current_user=user_a,
    )
    assert cfg["status"] == "PROPOSED"
    assert cfg["route"] == "ordered_job_sequence"

    with pytest.raises(HTTPException) as hdr_mismatch:
        get_planning_multi_job_route_config_route(
            x_tenant_id="tenant-b",
            current_user=user_a,
        )
    assert hdr_mismatch.value.status_code == 403

    tech = _make_tech(technician_id=61, tech_id="tech-mj-iso", tenant_id="tenant-a")
    j_ok = _make_job(job_id=911, tenant_id="tenant-a")
    j_foreign = _make_job(job_id=912, tenant_id="tenant-b")
    sqlite_db.add_all([tech, j_ok, j_foreign])
    sqlite_db.commit()

    # Cross-tenant job in batch MUST fail loudly with 403
    with pytest.raises(HTTPException) as cross_tenant:
        _run_sync(
            post_planning_multi_job_route_plan_route(
                schemas.MultiJobRoutePlanRequest(technician_id="tech-mj-iso", job_ids=[911, 912]),
                x_tenant_id="tenant-a",
                current_user=user_a,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert cross_tenant.value.status_code == 403


def test_multi_job_route_planning_fallback_and_strict_failure(sqlite_db, monkeypatch, caplog):
    redis = _DummyRedis()
    secret = "AIzaTimeoutMultiJobKey007"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_transition_session(asyncio.TimeoutError(f"gateway timeout ?key={secret}"))[0],
    )

    tech = _make_tech(technician_id=71, tech_id="tech-mj-fb", current_jobs=0, max_jobs=5)
    j1 = _make_job(job_id=921, lat=12.95, lng=77.60)
    j2 = _make_job(job_id=922, lat=12.97, lng=77.59)
    sqlite_db.add_all([tech, j1, j2])
    sqlite_db.commit()

    with caplog.at_level(logging.WARNING):
        fb_res = _run_sync(
            post_planning_multi_job_route_plan_route(
                schemas.MultiJobRoutePlanRequest(
                    technician_id="tech-mj-fb",
                    job_ids=[921, 922],
                    allow_fallback=True,
                ),
                correlation_id="corr-mj-fb",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert fb_res["status"] == "PROPOSED"
    assert fb_res["route"] == "ordered_job_sequence"
    assert fb_res["fallback_used"] is True
    assert "maps_timeout" in fb_res["fallback_reasons"]
    assert fb_res["rationale"]["signal_precision"] == "fallback_estimated"
    assert int(redis.get("metrics:multi_job_planning_fallback_total")) == 1
    assert secret not in str(fb_res)
    assert secret not in caplog.text

    with pytest.raises(HTTPException) as strict_exc:
        _run_sync(
            post_planning_multi_job_route_plan_route(
                schemas.MultiJobRoutePlanRequest(
                    technician_id="tech-mj-fb",
                    job_ids=[921, 922],
                    allow_fallback=False,
                ),
                correlation_id="corr-mj-504",
                x_tenant_id="tenant-a",
                current_user=_user("tenant-a"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert strict_exc.value.status_code == 504
    assert secret not in str(strict_exc.value.detail)
