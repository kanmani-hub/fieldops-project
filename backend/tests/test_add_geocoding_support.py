import asyncio
import logging
import os
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.models import AuditEvent, Job  # noqa: E402
from app.routes.gps import (  # noqa: E402
    GeocodeAddressRequest,
    get_gps_geocode_config_route,
    get_gps_geocode_status_route,
    post_gps_geocode_route,
)
from app.routes.jobs import (  # noqa: E402
    JobGeocodeRequest,
    geocode_job_location_endpoint,
)
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services.google_maps_client import (  # noqa: E402
    DEFAULT_GEOCODING_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    add_geocoding_support,
    get_geocode_cache_key,
    get_geocoding_config,
    get_geocoding_status,
    persist_job_geocoded_coordinates,
    validate_geocode_address,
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
    AuditEvent.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_job(db, *, tenant_id="tenant-a", location="100 Feet Road, Indiranagar, Bengaluru") -> Job:
    job = Job(
        tenant_id=tenant_id,
        customer_name="Priya Nair",
        location=location,
        issue_description="AC repair",
        priority="HIGH",
        service_type="HVAC",
        contact_number="+919876543210",
        preferred_service_date=date(2026, 12, 12),
        status="CREATED",
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _user(tenant_id="tenant-a", user_id="disp-1", role="DISPATCHER"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id, role=role)


def test_geocoding_contract_exports_and_validation(monkeypatch):
    expected = {
        "status": "SUPPORTED",
        "operation": "geocode",
        "result": "latitude_longitude",
    }

    assert DEFAULT_GEOCODING_CONFIG == expected
    assert add_geocoding_support() == expected
    assert gmaps_mod.AddGeocodingSupport() == expected
    assert gmaps_mod.Add_geocoding_support() == expected
    assert get_geocoding_status() == expected
    assert get_gps_geocode_status_route(authorization="Bearer tok") == expected

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyGeoTestKeyValue123456")
    cfg = get_geocoding_config(tenant_id="tenant-a", correlation_id="corr-geo-cfg-1")
    assert cfg["status"] == "SUPPORTED"
    assert cfg["handles_zero_results"] is True
    assert cfg["handles_ambiguous_results"] is True
    assert cfg["authoritative_model"] == "Job"
    assert get_gps_geocode_config_route(
        correlation_id="corr-geo-cfg-1",
        x_tenant_id="tenant-a",
        current_user=_user("tenant-a"),
    )["operation"] == "geocode"

    # Address validation edge cases
    assert validate_geocode_address("  12 MG Road, Bengaluru  ") == "12 MG Road, Bengaluru"
    for bad in ("", "  ", "ab", "!!!???", "12 MG\nRoad", "A" * 501, "AIzaSyEmbeddedSecretKey12345"):
        with pytest.raises(MapsAPIException) as exc_info:
            validate_geocode_address(bad)
        assert exc_info.value.status_code == "INVALID_REQUEST"


def test_geocode_success_caching_zero_results_and_ambiguous(monkeypatch, caplog):
    secret_key = "AIzaSyGeoSecretKey99887766"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    redis = _DummyRedis()
    client = GoogleMapsClient(redis, tenant_id="tenant-a", entity_id="job-1", correlation_id="corr-geo-1")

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

    # 1. Exact single match -> RESOLVED + cached without raw address in cache key or logs
    ok_payload = {
        "status": "OK",
        "results": [
            {
                "formatted_address": "100 Feet Rd, Indiranagar, Bengaluru",
                "place_id": "place-123",
                "geometry": {
                    "location": {"lat": 12.9715987, "lng": 77.6412345},
                    "location_type": "ROOFTOP",
                },
            }
        ],
    }
    caplog.set_level(logging.INFO)
    with patch("aiohttp.ClientSession", _make_session(ok_payload)):
        res = _run_sync(client.geocode_address("Private Street 42, Bengaluru", region="in"))

    assert res["status"] == "SUPPORTED"
    assert res["operation"] == "geocode"
    assert res["result"] == "latitude_longitude"
    assert res["provider_status"] == "OK"
    assert res["resolution_status"] == "RESOLVED"
    assert res["ambiguous"] is False
    assert res["latitude"] == 12.9715987
    assert res["longitude"] == 77.6412345
    assert res["cached"] is False
    assert secret_key not in caplog.text
    assert "Private Street 42" not in caplog.text
    expected_key = get_geocode_cache_key("Private Street 42, Bengaluru", region="in")
    assert expected_key in redis.data
    assert "Private Street 42" not in expected_key

    # Second call uses cache
    cached_res = _run_sync(client.geocode_address("Private Street 42, Bengaluru", region="in"))
    assert cached_res["cached"] is True
    assert cached_res["latitude"] == 12.9715987

    # 2. ZERO_RESULTS handled explicitly without tripping CB
    zero_payload = {"status": "ZERO_RESULTS", "results": []}
    with patch("aiohttp.ClientSession", _make_session(zero_payload)):
        zero_res = _run_sync(client.geocode_address("Nowhere Unknown Place 999"))
    assert zero_res["provider_status"] == "ZERO_RESULTS"
    assert zero_res["resolution_status"] == "NO_RESULT"
    assert zero_res["latitude"] is None
    assert zero_res["longitude"] is None
    assert client.cb.is_open() is False

    # 3. Multiple/ambiguous results -> AMBIGUOUS unless allow_ambiguous=True
    ambig_payload = {
        "status": "OK",
        "results": [
            {
                "formatted_address": "Springfield, IL, USA",
                "place_id": "pl-il",
                "geometry": {"location": {"lat": 39.7817, "lng": -89.6501}, "location_type": "APPROXIMATE"},
            },
            {
                "formatted_address": "Springfield, MO, USA",
                "place_id": "pl-mo",
                "geometry": {"location": {"lat": 37.2090, "lng": -93.2923}, "location_type": "APPROXIMATE"},
            },
        ],
    }
    with patch("aiohttp.ClientSession", _make_session(ambig_payload)):
        ambig_res = _run_sync(client.geocode_address("Springfield USA"))
    assert ambig_res["resolution_status"] == "AMBIGUOUS"
    assert ambig_res["ambiguous"] is True
    assert ambig_res["latitude"] is None
    assert len(ambig_res["candidates"]) == 2

    with patch("aiohttp.ClientSession", _make_session(ambig_payload)):
        disambig_res = _run_sync(client.geocode_address("Springfield USA", allow_ambiguous=True))
    assert disambig_res["resolution_status"] == "RESOLVED"
    assert disambig_res["latitude"] == 39.7817


def test_geocode_authoritative_job_persistence_and_tenant_isolation(sqlite_db, monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyJobPersistKey7777")
    job_a = _seed_job(sqlite_db, tenant_id="tenant-a", location="221B Baker St, London")
    job_b = _seed_job(sqlite_db, tenant_id="tenant-b", location="10 Downing St, London")
    redis = _DummyRedis()

    def _mock_session_ok():
        class _Resp:
            status = 200

            async def json(self):
                return {
                    "status": "OK",
                    "results": [
                        {
                            "formatted_address": "221B Baker St, London NW1 6XE",
                            "place_id": "pl-baker",
                            "geometry": {
                                "location": {"lat": 51.523767, "lng": -0.1585557},
                                "location_type": "ROOFTOP",
                            },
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

        return _Sess

    with patch("aiohttp.ClientSession", _mock_session_ok()):
        route_res = _run_sync(
            geocode_job_location_endpoint(
                job_id=job_a.id,
                payload=JobGeocodeRequest(persist=True),
                correlation_id="corr-job-geo-1",
                current_user=_user("tenant-a", role="DISPATCHER"),
                db=sqlite_db,
                redis_client=redis,
            )
        )

    assert route_res["persisted"] is True
    assert route_res["site_latitude"] == 51.523767
    assert route_res["site_longitude"] == -0.1585557
    sqlite_db.refresh(job_a)
    assert job_a.site_latitude == 51.523767
    assert job_a.site_address == "221B Baker St, London NW1 6XE"

    audits = sqlite_db.query(AuditEvent).filter(AuditEvent.job_id == str(job_a.id)).all()
    assert len(audits) == 1
    assert audits[0].event_type == "job_location_geocoded"
    assert audits[0].correlation_id == "corr-job-geo-1"

    # Cross-tenant job access must return 404
    with pytest.raises(HTTPException) as cross_job:
        _run_sync(
            geocode_job_location_endpoint(
                job_id=job_b.id,
                payload=JobGeocodeRequest(persist=True),
                correlation_id="corr-cross-job",
                current_user=_user("tenant-a", role="DISPATCHER"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert cross_job.value.status_code == 404

    # Cross-tenant header on /gps/geocode returns 403
    with pytest.raises(HTTPException) as cross_hdr:
        _run_sync(
            post_gps_geocode_route(
                payload=GeocodeAddressRequest(address="10 Downing St"),
                correlation_id="corr-hdr",
                x_tenant_id="tenant-b",
                current_user=_user("tenant-a"),
                db=sqlite_db,
                redis_client=redis,
            )
        )
    assert cross_hdr.value.status_code == 403

    # Non-resolved (NO_RESULT) geocode cannot be persisted onto Job
    with pytest.raises(ValueError, match="Cannot persist"):
        persist_job_geocoded_coordinates(
            sqlite_db,
            job_id=job_a.id,
            tenant_id="tenant-a",
            geocode_result={"resolution_status": "AMBIGUOUS", "latitude": None, "longitude": None},
        )


def test_geocode_timeout_rate_limit_and_secret_redaction(sqlite_db, monkeypatch, caplog):
    secret_key = "AIzaSyTimeoutLeakTest88888"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", secret_key)
    monkeypatch.setenv("GOOGLE_MAPS_MAX_RETRIES", "2")
    redis = _DummyRedis()

    class _TimeoutSession:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            raise asyncio.TimeoutError(
                f"Timed out calling https://maps.googleapis.com/maps/api/geocode/json?key={secret_key}"
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def _no_sleep(*args, **kwargs):
        return None

    caplog.set_level(logging.ERROR)
    with patch("aiohttp.ClientSession", _TimeoutSession), patch("asyncio.sleep", _no_sleep):
        with pytest.raises(HTTPException) as timeout_exc:
            _run_sync(
                post_gps_geocode_route(
                    payload=GeocodeAddressRequest(address="12 MG Road, Bengaluru"),
                    correlation_id="corr-geo-timeout",
                    x_tenant_id="tenant-a",
                    current_user=_user("tenant-a"),
                    db=sqlite_db,
                    redis_client=redis,
                )
            )
    assert timeout_exc.value.status_code == 504
    assert secret_key not in str(timeout_exc.value.detail)
    assert secret_key not in caplog.text

    # Rate limit 429 -> HTTP 429
    class _RateLimitSession:
        def __init__(self, timeout=None, **kwargs):
            pass

        def get(self, url, params=None, **kwargs):
            class _Resp:
                status = 429

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

            return _Resp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    with patch("aiohttp.ClientSession", _RateLimitSession), patch("asyncio.sleep", _no_sleep):
        with pytest.raises(HTTPException) as quota_exc:
            _run_sync(
                post_gps_geocode_route(
                    payload=GeocodeAddressRequest(address="12 MG Road, Bengaluru"),
                    correlation_id="corr-geo-429",
                    x_tenant_id="tenant-a",
                    current_user=_user("tenant-a"),
                    db=sqlite_db,
                    redis_client=redis,
                )
            )
    assert quota_exc.value.status_code == 429
