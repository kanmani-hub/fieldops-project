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
from app.routes.planning import (  # noqa: E402
    RouteOptimizationRequest,
    get_planning_route_optimization_config_route,
    get_planning_route_optimization_status_route,
    post_planning_route_optimization_propose_route,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.distance import DistanceScoringService  # noqa: E402
from app.services.eta_service import ETAService, RouteOptimizationService  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_ROUTE_OPTIMIZATION_CONFIG,
    AddRouteOptimization,
    Add_route_optimization,
    GoogleMapsClient,
    MapsAPIException,
    add_route_optimization,
    get_route_optimization_config,
    get_route_optimization_status,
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


def _make_matrix_session(distance_table: dict[tuple[str, str], tuple[int, int, int]] | Exception):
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
            if isinstance(distance_table, Exception):
                raise distance_table
            orig = (params or {}).get("origins", "")
            dest = (params or {}).get("destinations", "")
            dist_m, dur_s, traf_s = distance_table.get((orig, dest), (5000, 600, 720))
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
    lat: float | None = 12.9716,
    lng: float | None = 77.5946,
    sla_deadline: datetime | None = None,
    assigned_technician_id: int | None = None,
    customer_name: str = "Private Customer PII",
) -> Job:
    return Job(
        id=job_id,
        tenant_id=tenant_id,
        customer_name=customer_name,
        customer_email="pii@example.com",
        location="Bengaluru",
        issue_description="Field repair",
        priority=priority,
        service_type="HVAC",
        contact_number="+919999900000",
        preferred_service_date=date(2026, 12, 12),
        status=status,
        site_latitude=lat,
        site_longitude=lng,
        site_address="Secret Street 42, Bengaluru",
        sla_deadline=sla_deadline,
        assigned_technician_id=assigned_technician_id,
    )


def _make_tech(
    *,
    technician_id: int,
    tech_id: str,
    tenant_id: str = "tenant-a",
    technician_status: str = "AVAILABLE",
    current_jobs: int = 0,
    max_jobs: int = 5,
    lat: float | None = 12.9352,
    lng: float | None = 77.6245,
) -> Technician:
    return Technician(
        technician_id=technician_id,
        tech_id=tech_id,
        tenant_id=tenant_id,
        technician_name=f"Tech-{tech_id}",
        technician_skill="HVAC",
        technician_location="Bengaluru",
        technician_status=technician_status,
        current_jobs=current_jobs,
        max_jobs=max_jobs,
        latitude=lat,
        longitude=lng,
    )


def test_route_optimization_canonical_contract_and_map_boundary(monkeypatch):
    expected = {"status": "PROPOSED", "result": "optimized_route"}
    assert DEFAULT_ROUTE_OPTIMIZATION_CONFIG == expected
    assert get_route_optimization_status() == expected
    assert add_route_optimization() == expected
    assert AddRouteOptimization() == expected
    assert Add_route_optimization() == expected

    secret = "AIzaRouteOptSecret998877"
    cfg = get_route_optimization_config(
        env={"GOOGLE_MAPS_API_KEY": secret},
        tenant_id="tenant-a",
        correlation_id="corr-ro-cfg",
    )
    assert cfg["status"] == "PROPOSED"
    assert cfg["result"] == "optimized_route"
    assert cfg["domain_rules_owner"] == "FieldOpsDomainServices"
    assert cfg["mutates_assignments"] is False
    assert secret not in str(cfg)

    # Map provider returns pure distance/duration signals without domain business rules
    redis = _DummyRedis()
    fake_sess, captured = _make_matrix_session(
        {
            ("12.9352,77.6245", "12.9716,77.5946"): (8000, 600, 900),
            ("12.9352,77.6245", "12.95,77.6"): (3000, 300, 360),
        }
    )
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", fake_sess)

    svc = DistanceScoringService()
    signals = _run_sync(
        svc.calculate_route_signals(
            {"lat": 12.9352, "lng": 77.6245},
            [
                {"stop_id": "101", "lat": 12.9716, "lng": 77.5946},
                {"stop_id": "102", "lat": 12.95, "lng": 77.6},
            ],
            redis,
            tenant_id="tenant-a",
            correlation_id="corr-sig-1",
        )
    )
    assert len(signals) == 2
    assert len(captured) == 2
    assert signals[0]["stop_id"] == "101"
    assert signals[0]["distance_km"] == 8.0
    assert signals[0]["duration_minutes"] == 15.0
    assert signals[1]["distance_km"] == 3.0
    assert "sla_breached" not in signals[0]
    assert "is_emergency" not in signals[0]

    with pytest.raises(MapsAPIException) as bad_coords:
        _run_sync(
            svc.calculate_route_signals(
                {"lat": 95.0, "lng": 77.6},
                [{"stop_id": "101", "lat": 12.97, "lng": 77.59}],
                redis,
            )
        )
    assert bad_coords.value.status_code == "INVALID_REQUEST"


def test_propose_route_for_technician_respects_emergency_sla_determinism_and_no_mutation(
    sqlite_db, monkeypatch
):
    redis = _DummyRedis()
    now_utc = datetime.now(timezone.utc)
    secret = "AIzaDoNotLeakInRouteProposal"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)

    # Mock fast fallback OFF so we use Distance Matrix values deterministically
    fake_sess, _ = _make_matrix_session(
        {
            # Emergency job (id=103) is farthest geographically, LOW job (id=101) is closest!
            ("12.9352,77.6245", "12.94,77.62"): (1000, 120, 120),     # job 101 (LOW)
            ("12.9352,77.6245", "12.96,77.61"): (4000, 480, 540),     # job 102 (HIGH SLA breached)
            ("12.9352,77.6245", "12.99,77.58"): (9000, 900, 1080),    # job 103 (EMERGENCY)
        }
    )
    monkeypatch.setattr(gmaps_mod.aiohttp, "ClientSession", fake_sess)

    tech = _make_tech(
        technician_id=1,
        tech_id="tech-ro-1",
        tenant_id="tenant-a",
        technician_status="AVAILABLE",
        current_jobs=1,
        max_jobs=5,
        lat=12.9352,
        lng=77.6245,
    )
    j_low = _make_job(job_id=101, priority="LOW", status="CREATED", lat=12.94, lng=77.62)
    j_sla = _make_job(
        job_id=102,
        priority="HIGH",
        status="CREATED",
        lat=12.96,
        lng=77.61,
        sla_deadline=now_utc - timedelta(minutes=15),
    )
    j_emg = _make_job(job_id=103, priority="EMERGENCY", status="CREATED", lat=12.99, lng=77.58)
    j_done = _make_job(job_id=104, priority="HIGH", status="COMPLETED", lat=12.95, lng=77.61)
    j_other_assigned = _make_job(
        job_id=105, priority="HIGH", status="ASSIGNED", lat=12.95, lng=77.61, assigned_technician_id=99
    )
    sqlite_db.add_all([tech, j_low, j_sla, j_emg, j_done, j_other_assigned])
    sqlite_db.commit()

    eta_svc = ETAService(sqlite_db, redis, GoogleMapsClient(redis, tenant_id="tenant-a"))

    prop_a = _run_sync(
        eta_svc.propose_optimized_route(
            technician_id="tech-ro-1",
            job_ids=[101, 102, 103, 104, 105],
            tenant_id="tenant-a",
            correlation_id="corr-det-1",
        )
    )
    prop_b = _run_sync(
        eta_svc.propose_optimized_route(
            technician_id="tech-ro-1",
            job_ids=[105, 103, 101, 104, 102],
            tenant_id="tenant-a",
            correlation_id="corr-det-2",
        )
    )

    assert prop_a["status"] == "PROPOSED"
    assert prop_a["result"] == "optimized_route"
    assert prop_a["proposed_only"] is True
    assert prop_a["mutations_applied"] is False
    assert prop_a["tenant_id"] == "tenant-a"
    assert prop_a["correlation_id"] == "corr-det-1"

    # Order must strictly obey Emergency -> Breached SLA -> Low routine, deterministically
    order_a = [s["job_id"] for s in prop_a["optimized_route"]]
    order_b = [s["job_id"] for s in prop_b["optimized_route"]]
    assert order_a == [103, 102, 101]
    assert order_a == order_b

    assert prop_a["optimized_route"][0]["is_emergency"] is True
    assert prop_a["optimized_route"][1]["sla_breached"] is True
    assert {e["job_id"]: e["reason"] for e in prop_a["excluded_jobs"]} == {
        104: "terminal_job_status",
        105: "assigned_to_other_technician",
    }

    # Authoritative DB rows MUST remain untouched (non-mutating proposal!)
    sqlite_db.expire_all()
    assert sqlite_db.query(Job).filter(Job.id == 103).first().assigned_technician_id is None
    assert sqlite_db.query(Job).filter(Job.id == 103).first().status == "CREATED"
    assert sqlite_db.query(Technician).filter(Technician.tech_id == "tech-ro-1").first().current_jobs == 1

    # No PII or secrets in response
    serialized = str(prop_a)
    assert "Private Customer PII" not in serialized
    assert "pii@example.com" not in serialized
    assert secret not in serialized


def test_propose_route_enforces_availability_and_capacity_rules(sqlite_db, monkeypatch):
    redis = _DummyRedis()
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)

    t_offline = _make_tech(
        technician_id=10,
        tech_id="tech-off",
        technician_status="OFFLINE",
        current_jobs=0,
        max_jobs=5,
    )
    t_full = _make_tech(
        technician_id=11,
        tech_id="tech-full",
        technician_status="AVAILABLE",
        current_jobs=5,
        max_jobs=5,
    )
    j1 = _make_job(job_id=201, priority="HIGH", status="CREATED", lat=12.95, lng=77.61)
    j2 = _make_job(
        job_id=202,
        priority="MEDIUM",
        status="ASSIGNED",
        lat=12.96,
        lng=77.62,
        assigned_technician_id=11,
    )
    sqlite_db.add_all([t_offline, t_full, j1, j2])
    sqlite_db.commit()

    optimizer = RouteOptimizationService(sqlite_db, redis)

    off_prop = _run_sync(
        optimizer.propose_route_for_technician(
            technician_id="tech-off",
            job_ids=[201],
            tenant_id="tenant-a",
        )
    )
    assert off_prop["status"] == "PROPOSED"
    assert off_prop["optimized_route"] == []
    assert off_prop["excluded_jobs"] == [{"job_id": 201, "reason": "technician_unavailable"}]

    full_prop = _run_sync(
        optimizer.propose_route_for_technician(
            technician_id="tech-full",
            job_ids=[201, 202],
            tenant_id="tenant-a",
        )
    )
    assert [s["job_id"] for s in full_prop["optimized_route"]] == [202]
    assert full_prop["excluded_jobs"] == [{"job_id": 201, "reason": "at_max_capacity"}]


def test_job_dispatch_selection_ranking_fallback_and_secret_redaction(sqlite_db, monkeypatch, caplog):
    redis = _DummyRedis()
    secret = "AIzaSecretDispatchKey001"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_matrix_session(asyncio.TimeoutError(f"upstream timeout ?key={secret}"))[0],
    )

    job = _make_job(job_id=301, priority="EMERGENCY", status="CREATED", lat=12.9716, lng=77.5946)
    t_near = _make_tech(
        technician_id=21,
        tech_id="tech-near",
        technician_status="AVAILABLE",
        current_jobs=1,
        max_jobs=5,
        lat=12.9700,
        lng=77.5950,
    )
    t_far = _make_tech(
        technician_id=22,
        tech_id="tech-far",
        technician_status="AVAILABLE",
        current_jobs=0,
        max_jobs=5,
        lat=12.8500,
        lng=77.7000,
    )
    t_offline = _make_tech(
        technician_id=23,
        tech_id="tech-offline",
        technician_status="OFFLINE",
        current_jobs=0,
        max_jobs=5,
        lat=12.9710,
        lng=77.5945,
    )
    t_other_tenant = _make_tech(
        technician_id=24,
        tech_id="tech-other",
        tenant_id="tenant-b",
        technician_status="AVAILABLE",
        current_jobs=0,
        max_jobs=5,
        lat=12.9715,
        lng=77.5946,
    )
    sqlite_db.add_all([job, t_near, t_far, t_offline, t_other_tenant])
    sqlite_db.commit()

    optimizer = RouteOptimizationService(sqlite_db, redis)
    with caplog.at_level(logging.WARNING):
        res = _run_sync(
            optimizer.propose_technician_route_for_job(
                job_id=301,
                candidate_technician_ids=["tech-far", "tech-near", "tech-offline", "tech-other"],
                tenant_id="tenant-a",
                correlation_id="corr-job-opt-1",
            )
        )

    assert res["status"] == "PROPOSED"
    assert res["result"] == "optimized_route"
    assert res["proposed_only"] is True
    assert res["mutations_applied"] is False
    assert res["fallback_used"] is True
    assert "maps_timeout" in res["fallback_reasons"]
    assert res["recommended_technician"]["technician_id"] == "tech-near"
    assert [c["technician_id"] for c in res["optimized_route"]] == ["tech-near", "tech-far"]
    assert {e["technician_id"]: e["reason"] for e in res["excluded_candidates"]} == {
        "tech-offline": "not_available",
        "tech-other": "tenant_mismatch",
    }
    assert int(redis.get("metrics:route_optimization_total:job_dispatch_selection")) == 1
    assert int(redis.get("metrics:route_optimization_fallback_total")) >= 1
    assert secret not in str(res)
    assert secret not in caplog.text

    # Strict allow_fallback=False fails bounded with MapsAPIException
    with pytest.raises(MapsAPIException) as strict_exc:
        _run_sync(
            optimizer.propose_technician_route_for_job(
                job_id=301,
                candidate_technician_ids=["tech-near"],
                allow_fallback=False,
                tenant_id="tenant-a",
            )
        )
    assert strict_exc.value.status_code == "maps_timeout"
    assert secret not in str(strict_exc.value)


def test_planning_route_optimization_endpoints_and_tenant_isolation(sqlite_db, monkeypatch):
    user_a = _user("tenant-a")
    assert get_planning_route_optimization_status_route(current_user=user_a) == DEFAULT_ROUTE_OPTIMIZATION_CONFIG

    cfg = get_planning_route_optimization_config_route(
        correlation_id="corr-plan-cfg",
        x_tenant_id="tenant-a",
        current_user=user_a,
    )
    assert cfg["status"] == "PROPOSED"
    assert cfg["result"] == "optimized_route"

    with pytest.raises(HTTPException) as bad_cfg_tenant:
        get_planning_route_optimization_config_route(
            correlation_id="corr-plan-bad",
            x_tenant_id="tenant-b",
            current_user=user_a,
        )
    assert bad_cfg_tenant.value.status_code == 403

    redis = _DummyRedis()
    secret = "AIzaPlanningEndpointSecret"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "1")
    monkeypatch.setattr(
        gmaps_mod.aiohttp,
        "ClientSession",
        _make_matrix_session(asyncio.TimeoutError("gateway timeout"))[0],
    )

    tech = _make_tech(technician_id=31, tech_id="tech-p1", tenant_id="tenant-a", lat=12.93, lng=77.62)
    j1 = _make_job(job_id=401, tenant_id="tenant-a", priority="HIGH", lat=12.96, lng=77.60)
    j2 = _make_job(job_id=402, tenant_id="tenant-b", priority="HIGH", lat=12.96, lng=77.60)
    sqlite_db.add_all([tech, j1, j2])
    sqlite_db.commit()

    res = _run_sync(
        post_planning_route_optimization_propose_route(
            RouteOptimizationRequest(job_id=401, allow_fallback=True),
            correlation_id="corr-plan-post",
            x_tenant_id="tenant-a",
            current_user=user_a,
            db=sqlite_db,
            redis_client=redis,
        )
    )
    assert res["status"] == "PROPOSED"
    assert res["result"] == "optimized_route"
    assert res["proposed_only"] is True
    assert res["recommended_technician"]["technician_id"] == "tech-p1"
    assert res["correlation_id"] == "corr-plan-post"

    # Strict allow_fallback=False maps MapsAPIException("maps_timeout") to HTTP 504
    with pytest.raises(HTTPException) as timeout_http:
        _run_sync(
            post_planning_route_optimization_propose_route(
                RouteOptimizationRequest(job_id=401, allow_fallback=False),
                correlation_id="corr-plan-504",
                x_tenant_id="tenant-a",
                current_user=user_a,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert timeout_http.value.status_code == 504

    # Cross-tenant job denied (403)
    with pytest.raises(HTTPException) as cross_tenant_exc:
        _run_sync(
            post_planning_route_optimization_propose_route(
                RouteOptimizationRequest(job_id=402),
                correlation_id="corr-plan-403",
                x_tenant_id="tenant-a",
                current_user=user_a,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert cross_tenant_exc.value.status_code == 403

    # Invalid payload missing job_id and (technician_id, job_ids) -> 422
    with pytest.raises(HTTPException) as empty_exc:
        _run_sync(
            post_planning_route_optimization_propose_route(
                RouteOptimizationRequest(),
                correlation_id="corr-plan-422",
                x_tenant_id="tenant-a",
                current_user=user_a,
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert empty_exc.value.status_code == 422
