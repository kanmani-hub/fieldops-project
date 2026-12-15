import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import PreferenceAuditLog, Technician  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_technician_notification_preferences_config_endpoint,
    get_technician_notification_preferences_endpoint,
    get_technician_notification_preferences_status_endpoint,
    post_verify_technician_notification_preferences_endpoint,
    update_technician_notification_preferences_endpoint,
)
from app.services import fcm, notification_services, preferences  # noqa: E402
from app.services.notification_services import JobStatusEvent, NotificationRouter  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.deleted = []
        self.fail_ops = False

    def get(self, key):
        if self.fail_ops:
            raise RuntimeError("redis get failed")
        return self.store.get(key)

    def setex(self, key, ttl, val):
        if self.fail_ops:
            raise RuntimeError("redis setex failed")
        self.store[key] = val
        return True

    def delete(self, key):
        if self.fail_ops:
            raise RuntimeError("redis delete failed")
        self.deleted.append(key)
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Technician.__table__.create(bind=engine)
    PreferenceAuditLog.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_tech(
    db,
    *,
    tech_id="tech-pref-1",
    tenant_id="tenant-tp",
    prefs=None,
    sms_opt_out=0,
    fcm_token="ExponentPushToken[techPrefToken123456]",
):
    tech = Technician(
        tech_id=tech_id,
        tenant_id=tenant_id,
        technician_name="Arun",
        technician_skill="HVAC",
        technician_location="13.0,80.0",
        phone_number="+919876543210",
        fcm_token=fcm_token,
        sms_opt_out=sms_opt_out,
        notification_preferences=prefs,
    )
    db.add(tech)
    db.commit()
    return tech


def test_technician_preference_contract_and_exports():
    expected = {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": ["push", "sms", "email", "inapp"],
    }

    assert preferences.configure_technician_notification_preferences() == expected
    assert preferences.add_technician_notification_preferences() == expected
    assert preferences.get_technician_notification_preferences_status() == expected
    assert preferences.AddTechnicianNotificationPreferences() == expected
    assert preferences.Add_technician_notification_preferences() == expected

    assert fcm.configure_technician_notification_preferences() == expected
    assert notification_services.configure_technician_notification_preferences() == expected
    assert notification_services.get_technician_notification_preferences_status() == expected
    assert tasks.add_technician_notification_preferences_task() == expected
    assert tasks.AddTechnicianNotificationPreferencesTask() == expected
    assert tasks.Add_technician_notification_preferences_task() == expected

    cfg = preferences.get_technician_notification_preferences_config()
    assert cfg["status"] == "CONFIGURED"
    assert cfg["recipient_type"] == "technician"
    assert cfg["channels"] == ["push", "sms", "email", "inapp"]
    assert cfg["cache_key_pattern"] == "tech:prefs:{tenant_id}:{tech_id}"
    assert cfg["audit_logging"] is True
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"


def test_redis_caching_invalidation_audit_and_partial_merge(sqlite_db, monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(preferences, "get_redis_client", lambda: fake_redis)

    # Partial DB prefs merge cleanly with defaults
    _seed_tech(sqlite_db, prefs={"email_enabled": True})

    first = preferences.get_technician_preferences(
        sqlite_db, "tech-pref-1", tenant_id="tenant-tp"
    )
    assert first == {
        "sms_enabled": True,
        "push_enabled": True,
        "inapp_enabled": True,
        "email_enabled": True,
    }
    tenant_cache_key = "tech:prefs:tenant-tp:tech-pref-1"
    legacy_cache_key = "tech:prefs:tech-pref-1"
    assert tenant_cache_key in fake_redis.store

    # Warm legacy cache too to prove update invalidates both tenant-scoped and legacy keys
    fake_redis.store[legacy_cache_key] = json.dumps(first)

    updated = preferences.update_technician_preferences(
        sqlite_db,
        "tech-pref-1",
        {"push_enabled": False, "in_app_enabled": False},
        updated_by="tech-pref-1",
        tenant_id="tenant-tp",
        correlation_id="corr-tp-1",
    )
    assert updated == {
        "sms_enabled": True,
        "push_enabled": False,
        "inapp_enabled": False,
        "email_enabled": True,
    }
    assert tenant_cache_key in fake_redis.deleted
    assert legacy_cache_key in fake_redis.deleted
    assert tenant_cache_key not in fake_redis.store
    assert legacy_cache_key not in fake_redis.store

    # PreferenceAuditLog persisted accurately
    audit = (
        sqlite_db.query(PreferenceAuditLog)
        .filter(
            PreferenceAuditLog.tenant_id == "tenant-tp",
            PreferenceAuditLog.tech_id == "tech-pref-1",
        )
        .first()
    )
    assert audit is not None
    assert audit.updated_by == "tech-pref-1"
    assert audit.old_preferences["push_enabled"] is True
    assert audit.new_preferences["push_enabled"] is False
    assert audit.new_preferences["inapp_enabled"] is False

    # Re-reading repopulates fresh PostgreSQL state into Redis cleanly
    refreshed = preferences.get_technician_preferences(
        sqlite_db, "tech-pref-1", tenant_id="tenant-tp"
    )
    assert refreshed == updated

    # Redis outage degrades cleanly to PostgreSQL without crashing
    fake_redis.fail_ops = True
    fallback_prefs = preferences.get_technician_preferences(
        sqlite_db, "tech-pref-1", tenant_id="tenant-tp"
    )
    assert fallback_prefs == updated


def test_delivery_respects_all_channels_after_update_and_invalidation(
    sqlite_db, monkeypatch
):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(preferences, "get_redis_client", lambda: fake_redis)
    _seed_tech(sqlite_db, prefs={"sms_enabled": True, "push_enabled": True, "inapp_enabled": True, "email_enabled": False})

    # Prime Redis cache with push_enabled=True, then disable push and enable email
    preferences.get_technician_preferences(sqlite_db, "tech-pref-1", tenant_id="tenant-tp")
    preferences.update_technician_preferences(
        sqlite_db,
        "tech-pref-1",
        {"push_enabled": False, "email_enabled": True, "inapp_enabled": False},
        updated_by="admin-1",
        tenant_id="tenant-tp",
    )

    # 1. FCM skips push because invalidated cache reflects push_enabled=False
    post_spy = MagicMock()
    monkeypatch.setattr(requests, "post", post_spy)
    push_res = _run_sync(
        fcm.send_job_assignment_notification(
            db=sqlite_db,
            job_id="job-tp-1",
            tenant_id="tenant-tp",
            job_title="Repair",
            location="Chennai",
            tech_ids=["tech-pref-1"],
        )
    )
    assert push_res == {"sent": 0, "failed": 1, "delivery_ids": []}
    post_spy.assert_not_called()

    # 2. NotificationRouter channel gates honor sms/push/email/in_app consistently
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: sqlite_db)
    sqlite_db.close = lambda: None
    router = NotificationRouter(
        fcm_service=MagicMock(),
        sms_service=MagicMock(),
        email_service=MagicMock(),
        ws_manager=MagicMock(),
        redis_client=fake_redis,
    )
    event = JobStatusEvent(
        job_id="job-tp-1",
        tenant_id="tenant-tp",
        from_status="CREATED",
        to_status="ASSIGNED",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="Repair",
        job_location="Chennai",
        technician_id="tech-pref-1",
        technician_name="Arun",
        customer_id="cust-1",
        customer_name="Meera",
        customer_phone="+919876543210",
        customer_email="meera@example.com",
        eta="10 mins",
        notification_channels=[],
    )

    assert router._channel_allowed_for_recipient(event, "technician", "push") is False
    assert router._channel_allowed_for_recipient(event, "technician", "in_app") is False
    assert router._channel_allowed_for_recipient(event, "technician", "sms") is True
    assert router._channel_allowed_for_recipient(event, "technician", "email") is True
    assert _run_sync(router._check_preferences(event, "technician")) is True

    # Disabling remaining channels causes _check_preferences to block all technician delivery
    preferences.update_technician_preferences(
        sqlite_db,
        "tech-pref-1",
        {"sms_enabled": False, "email_enabled": False},
        updated_by="tech-pref-1",
        tenant_id="tenant-tp",
    )
    assert _run_sync(router._check_preferences(event, "technician")) is False


def test_tenant_isolation_validation_and_routes(sqlite_db, monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(preferences, "get_redis_client", lambda: fake_redis)
    _seed_tech(sqlite_db, tech_id="tech-shared", tenant_id="tenant-a", sms_opt_out=1)

    assert get_technician_notification_preferences_status_endpoint(
        authorization="Bearer tok"
    ) == {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": ["push", "sms", "email", "inapp"],
    }
    assert (
        get_technician_notification_preferences_config_endpoint(
            authorization="Bearer tok"
        )["recipient_type"]
        == "technician"
    )

    # sms_opt_out removes sms from eligible_channels even if sms_enabled=True
    got_a = get_technician_notification_preferences_endpoint(
        tech_id="tech-shared",
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert got_a["sms_opt_out"] is True
    assert "sms" not in got_a["eligible_channels"]
    assert "push" in got_a["eligible_channels"]
    assert "techPrefToken" not in json.dumps(got_a)

    # Cross-tenant access blocked cleanly (404)
    with pytest.raises(HTTPException) as exc_cross:
        get_technician_notification_preferences_endpoint(
            tech_id="tech-shared",
            x_tenant_id="tenant-b",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_cross.value.status_code == 404

    with pytest.raises(HTTPException) as exc_put_cross:
        update_technician_notification_preferences_endpoint(
            tech_id="tech-shared",
            payload={"push_enabled": False},
            request=SimpleNamespace(headers={"X-Correlation-ID": "corr-x"}),
            x_tenant_id="tenant-b",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_put_cross.value.status_code == 404

    # Same-tenant PUT updates and invalidates cache
    put_a = update_technician_notification_preferences_endpoint(
        tech_id="tech-shared",
        payload={"push_enabled": False, "email_enabled": True, "updated_by": "disp-a"},
        request=SimpleNamespace(headers={"X-Correlation-ID": "corr-put-a"}),
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert put_a["preferences"]["push_enabled"] is False
    assert put_a["preferences"]["email_enabled"] is True
    assert set(put_a["eligible_channels"]) == {"email", "inapp"}

    # POST verify endpoint
    verified = post_verify_technician_notification_preferences_endpoint(
        payload={"tech_id": "tech-shared", "channel": "email", "correlation_id": "corr-v"},
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert verified["status"] == "CONFIGURED"
    assert verified["checks"]["channel_enabled"] is True

    # Invalid inputs raise 422 cleanly
    with pytest.raises(HTTPException) as exc_bad_val:
        update_technician_notification_preferences_endpoint(
            tech_id="tech-shared",
            payload={"push_enabled": "not-a-bool"},
            request=SimpleNamespace(headers={}),
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_bad_val.value.status_code == 422

    with pytest.raises(HTTPException) as exc_bad_key:
        update_technician_notification_preferences_endpoint(
            tech_id="tech-shared",
            payload={"unknown_channel_enabled": True},
            request=SimpleNamespace(headers={}),
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_bad_key.value.status_code == 422

    with pytest.raises(HTTPException) as exc_bad_ch:
        post_verify_technician_notification_preferences_endpoint(
            payload={"channel": "carrier_pigeon"},
            x_tenant_id="tenant-a",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert exc_bad_ch.value.status_code == 422
