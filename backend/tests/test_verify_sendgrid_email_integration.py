import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import tasks  # noqa: E402
from app.routes.notifications import (  # noqa: E402
    get_sendgrid_email_verification_config_endpoint,
    get_sendgrid_email_verification_status_endpoint,
    post_verify_sendgrid_email_integration_endpoint,
)
from app.services import notification_services  # noqa: E402
from app.services.ai.FieldOpsAI.schemas.communication_configuration import (  # noqa: E402
    CommunicationChannelDisabledError,
)
from app.services.email.smtp_email import EmailResult  # noqa: E402
from app.services.notification_services import (  # noqa: E402
    JobStatusEvent,
    NotificationRouter,
    SendGridEmailService,
)


def _run_sync(coro):
    """Drive pure-async coroutines without opening a ProactorEventLoop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


async def _instant_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


async def _instant_sleep(_seconds):
    return None


def _build_event(customer_email="customer@example.com"):
    return JobStatusEvent(
        job_id="job-sg-100",
        tenant_id="tenant-sg",
        from_status="IN_PROGRESS",
        to_status="COMPLETED",
        actor_id="tech-1",
        actor_role="technician",
        reason=None,
        timestamp=datetime.now(timezone.utc),
        job_title="AC Repair",
        job_location="Adyar, Chennai",
        technician_id="tech-1",
        technician_name="Karthik",
        customer_id="cust-1",
        customer_name="Meera",
        customer_phone="+919876543210",
        customer_email=customer_email,
        eta=None,
        notification_channels=["email"],
    )


def test_sendgrid_verification_contract_and_exports():
    expected = {
        "status": "VERIFIED",
        "provider": "SendGrid",
        "channel": "email",
    }

    assert notification_services.verify_sendgrid_email_integration() == expected
    assert notification_services.get_sendgrid_email_verification_status() == expected
    assert notification_services.VerifySendGridEmailIntegration() == expected
    assert notification_services.Verify_sendgrid_email_integration() == expected
    assert notification_services.verify_sendgrid_status() == expected
    assert notification_services.verify_email_integration() == expected

    assert tasks.verify_sendgrid_email_integration_task() == expected
    assert tasks.VerifySendGridEmailIntegrationTask() == expected
    assert tasks.Verify_sendgrid_email_integration_task() == expected

    cfg = notification_services.get_sendgrid_email_verification_config()
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "SendGrid"
    assert cfg["channel"] == "email"
    assert cfg["accepted_status_codes"] == [200, 201, 202]
    assert cfg["subject_max_length"] == 78
    assert cfg["max_retries"] == 3
    assert cfg["pii_logging_redacted"] is True
    assert cfg["source_of_truth"] == "POSTGRESQL"
    assert cfg["tenant_isolation"] == "ENFORCED"


def test_sendgrid_credential_validation_masks_secrets_and_sender(monkeypatch):
    api_key = "SG.secret_sendgrid_key_1234567890"
    from_email = "notify-ops@fieldops.io"
    monkeypatch.setenv("SENDGRID_TEST_MODE", "false")
    monkeypatch.setenv("SENDGRID_API_KEY", api_key)
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", from_email)

    cred_status = notification_services.validate_sendgrid_credentials()
    assert cred_status["mode"] == "live"
    assert cred_status["credentials_valid"] is True
    assert cred_status["api_key_configured"] is True
    assert cred_status["api_key_valid_format"] is True
    assert cred_status["sender_configured"] is True
    assert cred_status["sender_valid"] is True

    serialized = json.dumps(cred_status)
    assert api_key not in serialized
    assert from_email not in serialized
    assert cred_status["api_key_masked"] == "SG.s...7890"
    assert cred_status["sender_masked"] == "n***@fieldops.io"

    # Rejects missing / dummy / malformed API key and invalid sender email
    monkeypatch.setenv("SENDGRID_API_KEY", "dummy-key")
    bad_key = notification_services.validate_sendgrid_credentials()
    assert bad_key["credentials_valid"] is False
    assert "SENDGRID_API_KEY" in bad_key["validation_error"]

    monkeypatch.setenv("SENDGRID_API_KEY", api_key)
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "not-an-email")
    bad_sender = notification_services.validate_sendgrid_credentials()
    assert bad_sender["credentials_valid"] is False
    assert bad_sender["sender_valid"] is False

    # Test mode allows missing API key with valid sender
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", from_email)
    monkeypatch.setenv("SENDGRID_TEST_MODE", "true")
    test_cred = notification_services.validate_sendgrid_credentials()
    assert test_cred["mode"] == "test"
    assert test_cred["credentials_valid"] is True


@pytest.mark.parametrize("status_code", [200, 201, 202])
def test_sendgrid_accepted_status_codes_and_no_pii_in_logs(
    monkeypatch, caplog, status_code
):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    fake_client = MagicMock()
    fake_client.send.return_value = SimpleNamespace(
        status_code=status_code,
        headers={"X-Message-Id": f"sg-msg-{status_code}"},
    )
    api_key = "SG.live_secret_token_987654321"
    recipient = "alice.private@example.com"
    secret_subject = "Confidential Service Summary"
    secret_html = "<p>Confidential HTML Token ABC-999</p>"

    service = SendGridEmailService(
        api_key=api_key,
        from_email="notifications@fieldops.io",
        test_mode=False,
        client=fake_client,
    )

    with caplog.at_level(logging.INFO):
        result = _run_sync(
            service.send_email(
                recipient,
                secret_subject,
                secret_html,
                plain_text="Confidential plain text",
                tenant_id="tenant-alpha",
                correlation_id="corr-sg-1",
                job_id="job-sg-1",
            )
        )

    assert result == EmailResult(
        success=True,
        message_id=f"sg-msg-{status_code}",
        status_code=status_code,
        simulated=False,
    )
    fake_client.send.assert_called_once()
    sent_mail = fake_client.send.call_args.args[0]
    mail_payload = json.dumps(sent_mail.get())
    assert "tenant-alpha" in mail_payload
    assert "corr-sg-1" in mail_payload

    # Logs must NOT expose recipient email, subject, HTML/plain content, or API key
    log_text = caplog.text
    assert recipient not in log_text
    assert "alice.private" not in log_text
    assert secret_subject not in log_text
    assert "Confidential HTML Token ABC-999" not in log_text
    assert "Confidential plain text" not in log_text
    assert api_key not in log_text


def test_sendgrid_test_mode_validation_retries_and_controlled_failures(
    monkeypatch, caplog
):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    # 1. Test mode succeeds without client call and without leaking PII in logs
    fake_client = MagicMock()
    test_service = SendGridEmailService(
        api_key="SG.test_key_12345678",
        from_email="notifications@fieldops.io",
        test_mode=True,
        client=fake_client,
    )
    with caplog.at_level(logging.INFO):
        sim_res = _run_sync(
            test_service.send_email(
                "vip.customer@example.com",
                "Service booked",
                "<p>Secret booking details</p>",
                tenant_id="tenant-test",
                correlation_id="corr-test",
            )
        )
    assert sim_res.success is True
    assert sim_res.simulated is True
    assert sim_res.status_code == 202
    assert sim_res.message_id.startswith("SGTEST_")
    fake_client.send.assert_not_called()
    assert "vip.customer@example.com" not in caplog.text
    assert "Secret booking details" not in caplog.text

    # 2. Invalid input & whitespace tenant_id return controlled failure
    live_service = SendGridEmailService(
        api_key="SG.live_key_1234567890",
        from_email="notifications@fieldops.io",
        test_mode=False,
        client=fake_client,
    )
    bad_rec = _run_sync(
        live_service.send_email("not-valid", "Sub", "<p>Ok</p>")
    )
    assert bad_rec.success is False
    assert "Invalid recipient" in bad_rec.error

    empty_html = _run_sync(
        live_service.send_email("customer@example.com", "Sub", "   ")
    )
    assert empty_html.success is False
    assert "HTML" in empty_html.error

    bad_tenant = _run_sync(
        live_service.send_email(
            "customer@example.com", "Sub", "<p>Ok</p>", tenant_id="   "
        )
    )
    assert bad_tenant.success is False
    assert "tenant_id" in bad_tenant.error

    # 3. Permanent HTTP 401 stops after 1 attempt without retrying
    fake_client.send.reset_mock()
    fake_client.send.return_value = SimpleNamespace(status_code=401, headers={})
    perm_res = _run_sync(
        live_service.send_email("customer@example.com", "Sub", "<p>Body</p>")
    )
    assert perm_res.success is False
    assert perm_res.status_code == 401
    assert fake_client.send.call_count == 1

    # 4. Transient 503 retries bounded to 3 attempts and recovers when provider succeeds
    fake_client.send.reset_mock()
    fake_client.send.side_effect = [
        SimpleNamespace(status_code=503, headers={}),
        SimpleNamespace(status_code=429, headers={}),
        SimpleNamespace(status_code=202, headers={"X-Message-Id": "sg-recovered"}),
    ]
    retry_ok = _run_sync(
        live_service.send_email("customer@example.com", "Sub", "<p>Body</p>")
    )
    assert retry_ok.success is True
    assert retry_ok.message_id == "sg-recovered"
    assert fake_client.send.call_count == 3

    # 5. Network TimeoutError exhausts bounded retries -> controlled failure
    fake_client.send.reset_mock()
    fake_client.send.side_effect = TimeoutError("SendGrid connection timed out")
    timeout_fail = _run_sync(
        live_service.send_email("customer@example.com", "Sub", "<p>Body</p>")
    )
    assert timeout_fail.success is False
    assert timeout_fail.status_code == 503
    assert fake_client.send.call_count == 3


def test_notification_router_send_email_boundary_and_routes(monkeypatch, caplog):
    monkeypatch.setattr(asyncio, "to_thread", _instant_to_thread)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    fake_client = MagicMock()
    fake_client.send.return_value = SimpleNamespace(
        status_code=202, headers={"X-Message-Id": "sg-router-1"}
    )
    sg_service = SendGridEmailService(
        api_key="SG.router_key_12345678",
        from_email="notifications@fieldops.io",
        test_mode=False,
        client=fake_client,
    )
    router = NotificationRouter(
        fcm_service=MagicMock(),
        sms_service=MagicMock(),
        email_service=sg_service,
        ws_manager=MagicMock(),
        redis_client=MagicMock(),
    )

    monkeypatch.setattr(
        router,
        "_evaluate_customer_delivery_policy",
        lambda **kwargs: SimpleNamespace(allowed=True, final_reason_code="ALLOWED"),
    )
    monkeypatch.setattr(
        router,
        "_generate_safe_communication",
        AsyncMock(
            return_value=SimpleNamespace(
                decision=SimpleNamespace(
                    output=SimpleNamespace(
                        subject="Service complete",
                        text_body="Thanks!",
                        html_body="<p>Your service is complete.</p>",
                    )
                )
            )
        ),
    )

    with caplog.at_level(logging.INFO):
        ok = _run_sync(
            router._send_email(
                _build_event("private.cust@example.com"),
                "customer",
                {},
                {"include_survey_link": True},
                "job_completed",
            )
        )
    assert ok is True
    sent_mail = fake_client.send.call_args.args[0]
    assert "https://fieldops.io/survey/job-sg-100" in json.dumps(sent_mail.get())
    assert "private.cust@example.com" not in caplog.text

    # Provider unexpected exception returns False safely without leaking recipient PII
    broken_email = MagicMock()
    broken_email.send_email = AsyncMock(side_effect=RuntimeError("provider crash"))
    router.email = broken_email
    with caplog.at_level(logging.ERROR):
        failed = _run_sync(
            router._send_email(
                _build_event("secret.cust@example.com"),
                "customer",
                {},
                {},
                "job_completed",
            )
        )
    assert failed is False
    assert "secret.cust@example.com" not in caplog.text

    # Empty HTML/text body skips email cleanly
    monkeypatch.setattr(
        router,
        "_generate_safe_communication",
        AsyncMock(
            return_value=SimpleNamespace(
                decision=SimpleNamespace(
                    output=SimpleNamespace(
                        subject="Valid Subject",
                        text_body="   ",
                        html_body="",
                    )
                )
            )
        ),
    )
    router.email = MagicMock()
    assert _run_sync(
        router._send_email(_build_event(), "customer", {}, {}, "job_completed")
    ) is False
    router.email.send_email.assert_not_called()

    # Policy block still enforces CommunicationChannelDisabledError
    monkeypatch.setattr(
        router,
        "_evaluate_customer_delivery_policy",
        lambda **kwargs: SimpleNamespace(
            allowed=False, final_reason_code="CUSTOMER_EMAIL_OPT_OUT"
        ),
    )
    with pytest.raises(CommunicationChannelDisabledError):
        _run_sync(
            router._send_email(_build_event(), "customer", {}, {}, "job_completed")
        )

    # Verification endpoints
    monkeypatch.setenv("SENDGRID_TEST_MODE", "true")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "notifications@fieldops.io")
    assert get_sendgrid_email_verification_status_endpoint(authorization="Bearer tok") == {
        "status": "VERIFIED",
        "provider": "SendGrid",
        "channel": "email",
    }
    cfg = get_sendgrid_email_verification_config_endpoint(authorization="Bearer tok")
    assert cfg["status"] == "VERIFIED"
    assert cfg["provider"] == "SendGrid"
    assert "notifications@fieldops.io" not in json.dumps(cfg)

    verify_ok = post_verify_sendgrid_email_integration_endpoint(
        payload={
            "to_email": "alice@example.com",
            "subject": "Service summary",
            "html_body": "<p>HTML body</p>",
        },
        x_tenant_id="tenant-sg-api",
        authorization="Bearer tok",
    )
    assert verify_ok["status"] == "VERIFIED"
    assert verify_ok["checks"]["tenant_id"] == "tenant-sg-api"
    assert "alice@example.com" not in json.dumps(verify_ok)

    verify_bad = post_verify_sendgrid_email_integration_endpoint(
        payload={"to_email": "bad-email", "subject": "s" * 90, "html_body": " "},
        x_tenant_id="tenant-sg-api",
        authorization="Bearer tok",
    )
    assert verify_bad["status"] == "FAILED"
    assert verify_bad["checks"]["recipient_validation"]["valid"] is False
    assert verify_bad["checks"]["content_validation"]["valid"] is False
