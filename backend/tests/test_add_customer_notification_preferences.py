import json
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import CustomerPreferenceAudit, CustomerProfile  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_customer_notification_preferences_config_endpoint,
    get_customer_notification_preferences_endpoint,
    get_customer_notification_preferences_status_endpoint,
    post_verify_customer_notification_preferences_endpoint,
    update_customer_notification_preferences_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.ai.FieldOpsAI.repositories.customer_profile_repository import (  # noqa: E402
    CustomerProfileRepository,
)
from app.services.ai.FieldOpsAI.schemas.customer_profile import (  # noqa: E402
    CustomerPreferenceUpdate,
)
from app.services.ai.FieldOpsAI.services.customer_preference_service import (  # noqa: E402
    CustomerPreferenceService,
    CustomerPreferenceValidationError,
    InvalidCustomerIdentifierError,
)
from app.services.notification_services import JobStatusEvent, NotificationRouter  # noqa: E402


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    CustomerProfile.__table__.create(bind=engine)
    CustomerPreferenceAudit.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_customer_preference_contract_and_exports():
    expected = {
        "status": "CONFIGURED",
        "recipient_type": "customer",
    }

    assert notification_services.configure_customer_notification_preferences() == expected
    assert notification_services.add_customer_notification_preferences() == expected
    assert notification_services.get_customer_notification_preferences_status() == expected
    assert notification_services.AddCustomerNotificationPreferences() == expected
    assert notification_services.Add_customer_notification_preferences() == expected
    assert notification_services.get_customer_preferences_status() == expected

    assert tasks.add_customer_notification_preferences_task() == expected
    assert tasks.AddCustomerNotificationPreferencesTask() == expected
    assert tasks.Add_customer_notification_preferences_task() == expected

    cfg = notification_services.get_customer_notification_preferences_config()
    assert cfg["status"] == "CONFIGURED"
    assert cfg["recipient_type"] == "customer"
    assert cfg["supported_channels"] == ["SMS", "EMAIL", "PUSH", "PORTAL"]
    assert "sms_enabled" in cfg["preference_states"]
    assert "email_enabled" in cfg["preference_states"]
    assert "push_enabled" in cfg["preference_states"]
    assert "portal_enabled" in cfg["preference_states"]
    assert cfg["mandatory_channel"] == "PORTAL"
    assert "safety_alert" in cfg["mandatory_notification_types"]
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"


def test_optional_channel_eligibility_vs_mandatory_operational_rules(sqlite_db):
    svc = CustomerPreferenceService(CustomerProfileRepository(sqlite_db))

    # 1. Compatibility defaults when no CustomerProfile exists
    defaults = svc.get_eligible_channels("tenant-a", "cust-new")
    assert defaults["source"] == "COMPATIBILITY_DEFAULT"
    assert defaults["optional_eligible_channels"] == ["SMS", "EMAIL", "PORTAL"]
    assert defaults["eligible_channels"] == ["SMS", "EMAIL", "PORTAL"]

    # 2. Customer opts out of SMS & EMAIL, enables PUSH
    svc.update_preferences(
        tenant_id="tenant-a",
        customer_id="cust-1",
        payload=CustomerPreferenceUpdate(
            sms_enabled=False,
            email_enabled=False,
            push_enabled=True,
            portal_enabled=True,
            preferred_locale="ta",
            timezone="Asia/Kolkata",
        ),
        actor_id="cust-1",
        actor_source="CUSTOMER",
        correlation_id="corr-pref-1",
    )

    optional = svc.get_eligible_channels("tenant-a", "cust-1")
    assert optional["source"] == "PROFILE"
    assert optional["revision"] == 1
    assert optional["preferred_locale"] == "ta"
    assert optional["mandatory_operational"] is False
    assert optional["optional_eligible_channels"] == ["PUSH", "PORTAL"]
    assert optional["eligible_channels"] == ["PUSH", "PORTAL"]

    sms_opt = svc.evaluate_channel_for_communication("tenant-a", "cust-1", "sms")
    assert sms_opt.allowed is False
    assert sms_opt.reason_code == "CUSTOMER_PREFERENCE_DISABLED"

    # 3. Mandatory / safety-critical operational messages are NOT bypassed by optional opt-out
    mandatory_eligibility = svc.get_eligible_channels(
        "tenant-a", "cust-1", notification_type="safety_alert"
    )
    assert mandatory_eligibility["mandatory_operational"] is True
    assert mandatory_eligibility["optional_eligible_channels"] == ["PUSH", "PORTAL"]
    assert mandatory_eligibility["eligible_channels"] == ["SMS", "EMAIL", "PUSH", "PORTAL"]

    sms_mandatory = svc.evaluate_channel_for_communication(
        "tenant-a", "cust-1", "SMS", notification_type="safety_alert"
    )
    assert sms_mandatory.allowed is True
    assert sms_mandatory.reason_code == "MANDATORY_OPERATIONAL_OVERRIDE"

    inapp_dec = svc.evaluate_channel("tenant-a", "cust-1", "in_app")
    assert inapp_dec.channel == "PORTAL"
    assert inapp_dec.allowed is True

    # Audit log captures change with correlation_id
    audit = (
        sqlite_db.query(CustomerPreferenceAudit)
        .filter(CustomerPreferenceAudit.tenant_id == "tenant-a")
        .first()
    )
    assert audit is not None
    assert audit.correlation_id == "corr-pref-1"
    assert audit.actor_source == "CUSTOMER"


def test_tenant_isolation_validation_router_and_endpoints(sqlite_db, monkeypatch):
    assert get_customer_notification_preferences_status_endpoint(
        authorization="Bearer tok"
    ) == {"status": "CONFIGURED", "recipient_type": "customer"}
    assert (
        get_customer_notification_preferences_config_endpoint(
            authorization="Bearer tok"
        )["recipient_type"]
        == "customer"
    )

    req = SimpleNamespace(headers={"X-Correlation-ID": "corr-put-1"})
    # Update customer-shared in tenant-alpha ONLY
    put_res = update_customer_notification_preferences_endpoint(
        customer_id="cust-shared",
        payload={"sms_enabled": False, "email_enabled": True},
        request=req,
        x_tenant_id="tenant-alpha",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert put_res["status"] == "CONFIGURED"
    assert put_res["preferences"]["sms_enabled"] is False
    assert put_res["preferences"]["tenant_id"] == "tenant-alpha"

    # Reading same customer_id in tenant-beta still gets compatibility defaults (isolated)
    beta_res = get_customer_notification_preferences_endpoint(
        customer_id="cust-shared",
        x_tenant_id="tenant-beta",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert beta_res["preferences"]["source"] == "COMPATIBILITY_DEFAULT"
    assert beta_res["preferences"]["sms_enabled"] is True

    # Verify NotificationRouter.get_customer_eligible_channels reads tenant-alpha profile
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: sqlite_db)
    router = NotificationRouter(
        fcm_service=MagicMock(),
        sms_service=MagicMock(),
        email_service=MagicMock(),
        ws_manager=MagicMock(),
        redis_client=MagicMock(),
    )
    router_elig = router.get_customer_eligible_channels(
        tenant_id="tenant-alpha",
        customer_id="cust-shared",
    )
    assert router_elig["optional_eligible_channels"] == ["EMAIL", "PORTAL"]

    # POST verify endpoint supports updates + mandatory check + tenant_id
    verify_res = post_verify_customer_notification_preferences_endpoint(
        payload={
            "customer_id": "cust-shared",
            "channel": "SMS",
            "notification_type": "emergency_cancellation",
            "correlation_id": "corr-verify-1",
        },
        x_tenant_id="tenant-alpha",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert verify_res["status"] == "CONFIGURED"
    assert verify_res["checks"]["mandatory_operational"] is True
    assert verify_res["checks"]["channel_decision"]["allowed"] is True
    assert (
        verify_res["checks"]["channel_decision"]["reason_code"]
        == "MANDATORY_OPERATIONAL_OVERRIDE"
    )
    # Secrets never exposed
    assert "tok" not in json.dumps(verify_res)

    # Validation failures map to 422 cleanly
    with pytest.raises(HTTPException) as bad_ch:
        post_verify_customer_notification_preferences_endpoint(
            payload={"channel": "CARRIER_PIGEON"},
            x_tenant_id="tenant-alpha",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_ch.value.status_code == 422

    with pytest.raises(HTTPException) as bad_id:
        get_customer_notification_preferences_endpoint(
            customer_id="   ",
            x_tenant_id="tenant-alpha",
            authorization="Bearer tok",
            db=sqlite_db,
        )
    assert bad_id.value.status_code == 422

    with pytest.raises((CustomerPreferenceValidationError, InvalidCustomerIdentifierError)):
        svc = CustomerPreferenceService(CustomerProfileRepository(sqlite_db))
        svc.evaluate_channel("tenant-alpha", "bad/id", "SMS")
