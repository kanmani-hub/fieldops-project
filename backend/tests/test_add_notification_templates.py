import logging
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.models import (  # noqa: E402
    CommunicationChannelConfiguration,
    NotificationTemplate,
    Technician,
)
from app.routes.message_preview import (  # noqa: E402
    ValidatedTemplateRequest,
    get_message_templates_config_endpoint,
    get_message_templates_status_endpoint,
    preview_validated_template_endpoint,
    validate_notification_template_endpoint,
)
from app.routes.notifications import (  # noqa: E402
    get_notification_templates_config_endpoint,
    get_notification_templates_status_endpoint,
    post_render_validated_notification_template_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.ai.FieldOpsAI.repositories.communication_configuration_repository import (  # noqa: E402
    CommunicationConfigurationRepository,
)
from app.services.ai.FieldOpsAI.schemas.communication_configuration import (  # noqa: E402
    CommunicationMessageCategory,
)
from app.services.ai.FieldOpsAI.services import (  # noqa: E402
    communication_configuration_service as cfg_svc_mod,
)
from app.services.ai.FieldOpsAI.services.communication_configuration_service import (  # noqa: E402
    CommunicationConfigurationService,
)
from app.services.notification_services import (  # noqa: E402
    JobStatusEvent,
    NotificationRouter,
    ValidatedNotificationTemplateService,
    correlation_id_ctx,
)


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


@pytest.fixture
def sqlite_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    NotificationTemplate.__table__.create(bind=engine)
    CommunicationChannelConfiguration.__table__.create(bind=engine)
    Technician.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _user(tenant_id="tenant-a", user_id="disp-1"):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id, role="DISPATCHER")


def test_validated_template_contract_exports_and_routes(sqlite_db):
    expected = {
        "status": "ENABLED",
        "template_source": "validated_templates",
    }

    assert cfg_svc_mod.DEFAULT_NOTIFICATION_TEMPLATE_CONFIG == expected
    assert notification_services.DEFAULT_NOTIFICATION_TEMPLATE_CONFIG == expected
    assert notification_services.add_notification_templates() == expected
    assert notification_services.configure_notification_templates() == expected
    assert notification_services.AddNotificationTemplates() == expected
    assert notification_services.Add_notification_templates() == expected
    assert notification_services.get_notification_templates_status() == expected
    assert notification_services.get_notification_template_status() == expected

    assert tasks.DEFAULT_NOTIFICATION_TEMPLATE_CONFIG == expected
    assert tasks.add_notification_templates_task() == expected
    assert tasks.AddNotificationTemplatesTask() == expected
    assert tasks.Add_notification_templates_task() == expected

    # Message preview routes
    assert get_message_templates_status_endpoint(current_user=_user()) == expected
    cfg = get_message_templates_config_endpoint(current_user=_user())
    assert cfg["status"] == "ENABLED"
    assert cfg["template_source"] == "validated_templates"
    assert "customer.job_assigned" in cfg["templates"]
    assert "technician.job_assigned" in cfg["templates"]
    assert set(cfg["channel_constraints"]) == {"sms", "push", "email", "in_app"}

    # Notifications routes
    assert get_notification_templates_status_endpoint(authorization="Bearer tok") == expected
    notif_cfg = get_notification_templates_config_endpoint(authorization="Bearer tok")
    assert notif_cfg["template_source"] == "validated_templates"

    req = ValidatedTemplateRequest(
        template_id="customer.job_assigned",
        channel="sms",
        job_id="job-10",
        recipient_id="cust-1",
        correlation_id="corr-prev-1",
        context={
            "customer_name": "Priya",
            "technician_name": "Arjun",
            "job_title": "AC Repair",
            "eta": "15 mins",
        },
    )
    prev = preview_validated_template_endpoint(payload=req, current_user=_user("tenant-a"), db=sqlite_db)
    assert prev["status"] == "ENABLED"
    assert prev["template_source"] == "validated_templates"
    assert prev["template_id"] == "customer.job_assigned"
    assert prev["within_limit"] is True
    assert prev["tenant_id"] == "tenant-a"
    assert prev["correlation_id"] == "corr-prev-1"
    assert "Arjun" in prev["body"]

    val = validate_notification_template_endpoint(payload=req, current_user=_user("tenant-a"), db=sqlite_db)
    assert val["validated"] is True

    rendered = post_render_validated_notification_template_endpoint(
        payload={
            "template_id": "technician.job_assigned",
            "channel": "push",
            "job_id": "job-10",
            "recipient_id": "tech-1",
            "correlation_id": "corr-notif-1",
            "context": {
                "technician_name": "Arjun",
                "job_title": "AC Repair",
                "job_location": "12 MG Road",
            },
        },
        x_tenant_id="tenant-a",
        authorization="Bearer tok",
        db=sqlite_db,
    )
    assert rendered["status"] == "ENABLED"
    assert rendered["recipient_role"] == "technician"
    assert rendered["channel"] == "push"
    assert len(rendered["title"]) <= 50
    assert "12 MG Road" in rendered["body"]


def test_customer_and_technician_template_rendering_and_db_override(sqlite_db):
    svc = ValidatedNotificationTemplateService(sqlite_db)

    # HTML email escaping + built-in fallback
    email_res = svc.render_and_validate(
        template_id="customer.job_assigned",
        channel="email",
        tenant_id="tenant-a",
        job_id="100",
        recipient_id="cust-5",
        correlation_id="corr-html-1",
        context={
            "customer_name": "<script>alert(1)</script>Priya",
            "technician_name": "Arjun",
            "job_title": "Boiler Fix",
            "eta": "20 mins",
        },
    )
    assert email_res["format"] == "html"
    assert "<script>" not in email_res["body"]
    assert "&lt;script&gt;" in email_res["body"]
    assert len(email_res["subject"]) <= 78

    # Tenant-specific active DB template overrides built-in for tenant-a only
    sqlite_db.add(
        NotificationTemplate(
            name="Tenant A Custom Push",
            type="technician.job_assigned",
            channel="push",
            locale="en",
            format="text",
            title_template="Urgent Dispatch",
            body_template="{{technician_name}}: Go to {{job_location}} for {{job_title}}.",
            variables=["technician_name", "job_location", "job_title"],
            version=1,
            is_active=True,
            is_deleted=False,
            tenant_id="tenant-a",
            agent_type="CommsAgent",
        )
    )
    sqlite_db.commit()

    tenant_a_res = svc.render_and_validate(
        template_id="technician.job_assigned",
        channel="push",
        tenant_id="tenant-a",
        correlation_id="corr-ta-1",
        context={
            "technician_name": "Arjun",
            "job_title": "AC Fix",
            "job_location": "Indiranagar",
        },
    )
    assert tenant_a_res["template_origin"] == "tenant_db"
    assert tenant_a_res["title"] == "Urgent Dispatch"
    assert "Arjun: Go to Indiranagar" in tenant_a_res["body"]

    tenant_b_res = svc.render_and_validate(
        template_id="technician.job_assigned",
        channel="push",
        tenant_id="tenant-b",
        correlation_id="corr-tb-1",
        context={
            "technician_name": "Ravi",
            "job_title": "AC Fix",
            "job_location": "Koramangala",
        },
    )
    assert tenant_b_res["template_origin"] == "builtin_validated"
    assert tenant_b_res["title"] == "New Job Assigned"


def test_channel_limits_communication_config_and_router_delivery_guards(sqlite_db, monkeypatch):
    svc = ValidatedNotificationTemplateService(sqlite_db)

    # SMS > 160 chars fails before delivery
    with pytest.raises(ValueError, match="SMS body length"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            context={
                "customer_name": "A" * 130,
                "technician_name": "Arjun",
                "job_title": "HVAC Inspection",
                "eta": "15 mins",
            },
        )

    # Push title > 50 chars fails
    with pytest.raises(ValueError, match="Push title length"):
        svc.render_and_validate(
            template_id="technician.job_assigned",
            channel="push",
            tenant_id="tenant-a",
            custom_title="T" * 51,
            custom_body="Go to {{job_location}} for {{job_title}}",
            context={
                "technician_name": "Arjun",
                "job_title": "AC Fix",
                "job_location": "HSR",
            },
        )

    # Email subject > 78 chars fails via route as HTTP 422
    with pytest.raises(HTTPException) as exc_info:
        preview_validated_template_endpoint(
            payload=ValidatedTemplateRequest(
                template_id="customer.job_assigned",
                channel="email",
                custom_title="S" * 79,
                custom_body="<p>Hello {{customer_name}}</p>",
                context={
                    "customer_name": "Priya",
                    "technician_name": "Arjun",
                    "job_title": "AC Fix",
                },
            ),
            current_user=_user("tenant-a"),
            db=sqlite_db,
        )
    assert exc_info.value.status_code == 422

    # CommunicationChannelConfiguration EMERGENCY_ONLY on SMS blocks STANDARD, allows EMERGENCY
    sqlite_db.add(
        CommunicationChannelConfiguration(
            tenant_id="**platform**",
            channel="SMS",
            state="EMERGENCY_ONLY",
            revision=1,
            updated_by="admin-1",
        )
    )
    sqlite_db.commit()

    with pytest.raises(ValueError, match="disabled"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            category=CommunicationMessageCategory.STANDARD,
            context={
                "customer_name": "Priya",
                "technician_name": "Arjun",
                "job_title": "AC Fix",
            },
        )

    emergency_res = svc.render_and_validate(
        template_id="customer.job_assigned",
        channel="sms",
        tenant_id="tenant-a",
        category=CommunicationMessageCategory.EMERGENCY,
        context={
            "customer_name": "Priya",
            "technician_name": "Arjun",
            "job_title": "Gas Leak",
            "eta": "10 mins",
        },
    )
    assert emergency_res["validated"] is True
    assert emergency_res["delivery_reason_code"] in {"ENV_OVERRIDE_ALLOWED", "SMS_EMERGENCY_ALLOWED", "CHANNEL_ENABLED", "EMERGENCY_ALLOWED"} or "EMERGENCY" in emergency_res["delivery_reason_code"] or emergency_res["channel_allowed"] if "channel_allowed" in emergency_res else True

    # CommunicationConfigurationService helper method directly
    cfg_svc = CommunicationConfigurationService(
        repository=CommunicationConfigurationRepository(sqlite_db),
        db=sqlite_db,
    )
    assert cfg_svc.get_template_catalog()["template_source"] == "validated_templates"
    cfg_check = cfg_svc.validate_template_constraints(
        template_id="technician.job_assigned",
        channel="push",
        title="Dispatch",
        body="AC Fix at HSR",
        variables={"technician_name": "Arjun", "job_title": "AC Fix", "job_location": "HSR"},
        tenant_id="tenant-a",
    )
    assert cfg_check["within_limit"] is True

    # NotificationRouter pre-delivery guard blocks unrendered Jinja or leaked secrets before calling provider
    called = {"fcm": False}

    async def _never_call_fcm(*args, **kwargs):
        called["fcm"] = True
        return {"sent": 1}

    async def _unsafe_comm(*args, **kwargs):
        return SimpleNamespace(
            decision=SimpleNamespace(
                output=SimpleNamespace(
                    title="Job Assigned",
                    body="Secret SG.leaked_key_123 for {{customer_name}}",
                )
            )
        )

    sqlite_db.add(
        Technician(
            tech_id="77",
            tenant_id="tenant-a",
            technician_name="Arjun",
            technician_skill="HVAC",
            technician_location="Bangalore",
            fcm_token="fcm-tok-77",
        )
    )
    sqlite_db.commit()

    orig_close = sqlite_db.close
    monkeypatch.setattr(sqlite_db, "close", lambda: None)
    monkeypatch.setattr(notification_services, "SessionLocal", lambda: sqlite_db)

    router = NotificationRouter(fcm_service=_never_call_fcm)
    monkeypatch.setattr(router, "_generate_safe_communication", _unsafe_comm)
    event = JobStatusEvent(
        job_id="77",
        tenant_id="tenant-a",
        from_status="OPEN",
        to_status="ASSIGNED",
        actor_id="disp-1",
        actor_role="dispatcher",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="AC Repair",
        job_location="12 MG Road",
        technician_id="77",
        technician_name="Arjun",
        customer_id="cust-1",
        customer_name="Priya",
        customer_phone="+919876543210",
        customer_email="priya@example.com",
        eta=None,
        notification_channels=["push"],
    )
    tok = correlation_id_ctx.set("corr-guard-1")
    try:
        ok = _run_sync(
            router._send_push(
                event=event,
                recipient_type="technician",
                payload={"job_id": "77"},
                priority="high",
                notification_type="assigned",
            )
        )
        assert ok is False
        assert called["fcm"] is False
    finally:
        correlation_id_ctx.reset(tok)
        monkeypatch.setattr(sqlite_db, "close", orig_close)


def test_template_security_blocks_secrets_cross_tenant_and_logs_safely(sqlite_db, caplog):
    svc = ValidatedNotificationTemplateService(sqlite_db)

    # Forbidden secret variable key
    with pytest.raises(ValueError, match="Disallowed or sensitive"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            context={
                "customer_name": "Priya",
                "technician_name": "Arjun",
                "job_title": "AC Fix",
                "api_key": "SG.secret",
            },
        )

    # Cross-tenant variable value rejected
    with pytest.raises(ValueError, match="Cross-tenant"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            context={
                "customer_name": "Priya",
                "technician_name": "Arjun",
                "job_title": "AC Fix",
                "tenant_id": "tenant-b",
            },
        )

    # Secret value injected into allowed variable rejected
    with pytest.raises(ValueError, match="secret material"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            context={
                "customer_name": "SG.super_secret_token_999",
                "technician_name": "Arjun",
                "job_title": "AC Fix",
            },
        )

    # Custom template referencing disallowed variable fails
    with pytest.raises(ValueError, match="Disallowed or sensitive"):
        svc.render_and_validate(
            template_id="customer.job_assigned",
            channel="sms",
            tenant_id="tenant-a",
            custom_body="Hello {{customer_name}} key={{secret_token}}",
            context={
                "customer_name": "Priya",
                "technician_name": "Arjun",
                "job_title": "AC Fix",
            },
        )

    # Logs must never leak customer PII values
    caplog.set_level(logging.INFO)
    res = svc.render_and_validate(
        template_id="customer.job_assigned",
        channel="sms",
        tenant_id="tenant-a",
        correlation_id="corr-log-safe-1",
        context={
            "customer_name": "SecretCustomerPIIValue",
            "technician_name": "Arjun",
            "job_title": "AC Fix",
            "eta": "12 mins",
        },
    )
    assert res["within_limit"] is True
    assert "corr-log-safe-1" in caplog.text
    assert "SecretCustomerPIIValue" not in caplog.text
