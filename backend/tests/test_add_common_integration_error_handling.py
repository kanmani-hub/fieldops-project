import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.context import correlation_id_ctx  # noqa: E402
from app.services import google_maps_client as gmaps_mod  # noqa: E402
from app.services import notification_services as notif_mod  # noqa: E402
from app.services.ai.integrations import communication_integration as comm_mod  # noqa: E402
from app.services.ai.integrations.communication_integration import (  # noqa: E402
    CommunicationIntegration,
    CommunicationIntegrationError,
)
from app.services.google_maps_client import MapsAPIException  # noqa: E402
from app.services.integration_errors import (  # noqa: E402
    DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG,
    AddCommonIntegrationErrorHandling,
    Add_common_integration_error_handling,
    IntegrationError,
    IntegrationErrorCategory,
    add_common_integration_error_handling,
    classify_integration_error,
    get_common_integration_error_config,
    get_common_integration_error_status,
    handle_integration_error,
    normalize_integration_error,
    sanitize_integration_error,
)
from app.services.notification_services import handle_provider_failures  # noqa: E402


def _run_sync(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


def test_common_integration_error_canonical_contract_and_reexports():
    expected = {
        "status": "STANDARDIZED",
        "error_categories": [
            "TIMEOUT",
            "AUTH",
            "RATE_LIMIT",
            "VALIDATION",
            "PROVIDER",
            "NETWORK",
        ],
    }
    assert DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG == expected
    assert get_common_integration_error_status() == expected
    assert add_common_integration_error_handling() == expected
    assert AddCommonIntegrationErrorHandling() == expected
    assert Add_common_integration_error_handling() == expected
    assert gmaps_mod.DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG == expected
    assert notif_mod.DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG == expected
    assert comm_mod.DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG == expected

    cfg = get_common_integration_error_config(tenant_id="tenant-a", correlation_id="corr-cie-cfg")
    assert cfg["status"] == "STANDARDIZED"
    assert cfg["preserves_internal_diagnostics"] is True
    assert cfg["redacts_secrets_and_credentials"] is True
    assert cfg["tenant_id"] == "tenant-a"
    assert cfg["correlation_id"] == "corr-cie-cfg"


def test_classify_and_normalize_all_six_categories_and_maps_bridge():
    assert classify_integration_error(asyncio_timeout := TimeoutError("read timed out")) == IntegrationErrorCategory.TIMEOUT
    assert classify_integration_error(None, status_code=401) == IntegrationErrorCategory.AUTH
    assert classify_integration_error(None, status_code=429) == IntegrationErrorCategory.RATE_LIMIT
    assert classify_integration_error(ValueError("bad input")) == IntegrationErrorCategory.VALIDATION
    assert classify_integration_error(ConnectionError("reset by peer")) == IntegrationErrorCategory.NETWORK
    assert classify_integration_error(None, status_code=503) == IntegrationErrorCategory.PROVIDER

    # Google Maps MapsAPIException bridge across categories
    cases = [
        ("maps_timeout", IntegrationErrorCategory.TIMEOUT, True, 504),
        ("REQUEST_DENIED", IntegrationErrorCategory.AUTH, False, 502),
        ("OVER_QUERY_LIMIT", IntegrationErrorCategory.RATE_LIMIT, True, 429),
        ("INVALID_REQUEST", IntegrationErrorCategory.VALIDATION, False, 422),
        ("maps_unavailable", IntegrationErrorCategory.NETWORK, True, 503),
        ("maps_error", IntegrationErrorCategory.PROVIDER, True, 502),
    ]
    for code, exp_cat, exp_retry, exp_http in cases:
        exc = MapsAPIException(code, f"raw provider failure ?key=AIzaMapsLeakSecret001 {code}")
        err = exc.to_integration_error(
            operation="distance_matrix",
            tenant_id="tenant-a",
            entity_id="job-101",
            correlation_id="corr-map-err",
        )
        assert isinstance(err, IntegrationError)
        assert err.category == exp_cat
        assert err.retryable is exp_retry
        assert err.http_status == exp_http
        assert err.tenant_id == "tenant-a"
        assert err.entity_id == "job-101"
        assert err.correlation_id == "corr-map-err"
        assert "AIzaMapsLeakSecret001" not in err.safe_message
        assert "AIzaMapsLeakSecret001" not in str(err.internal_diagnostics)
        pub = err.to_public_dict()
        assert pub["error_category"] == exp_cat.value
        assert pub["provider"] == "google_maps"
        assert pub["operation"] == "distance_matrix"
        assert "AIzaMapsLeakSecret001" not in str(pub)
        assert "internal_diagnostics" not in pub


def test_secret_and_raw_credential_redaction_and_internal_diagnostics_logging(caplog):
    raw_msg = (
        "Failed calling https://svc_user:SuperPass123@api.twilio.com/2010-04-01 "
        "?key=AIzaGoogleLeakKey999 Bearer jwt.token.secret99 SG.sendgridSecretKey12345 "
        + ("AC" + "1234567890abcdef" * 2) + " auth_token=mySecretToken99"
    )
    sanitized = sanitize_integration_error(raw_msg)
    for leak in (
        "SuperPass123",
        "AIzaGoogleLeakKey999",
        "jwt.token.secret99",
        "SG.sendgridSecretKey12345",
        ("AC" + "1234567890abcdef" * 2),
        "mySecretToken99",
    ):
        assert leak not in sanitized

    with caplog.at_level(logging.ERROR):
        public_err = handle_integration_error(
            RuntimeError(raw_msg),
            provider="twilio",
            operation="send_sms",
            status_code=401,
            error_code="20003",
            tenant_id="tenant-sec",
            entity_id="job-55",
            correlation_id="corr-sec-1",
            raise_error=False,
        )

    assert public_err["status"] == "ERROR"
    assert public_err["error_category"] == "AUTH"
    assert public_err["retryable"] is False
    assert public_err["provider"] == "twilio"
    assert public_err["operation"] == "send_sms"
    assert public_err["tenant_id"] == "tenant-sec"
    assert public_err["entity_id"] == "job-55"
    assert public_err["correlation_id"] == "corr-sec-1"
    # Public API payload uses safe generic message (not raw provider stack/details)
    assert public_err["message"] == "Upstream integration authentication or authorization failed."

    for leak in (
        "SuperPass123",
        "AIzaGoogleLeakKey999",
        "jwt.token.secret99",
        "SG.sendgridSecretKey12345",
        ("AC" + "1234567890abcdef" * 2),
        "mySecretToken99",
    ):
        assert leak not in str(public_err)
        assert leak not in caplog.text

    # Calling with raise_error=True raises standardized IntegrationError
    with pytest.raises(IntegrationError) as raised_exc:
        handle_integration_error(
            TimeoutError("upstream timeout"),
            provider="fcm",
            operation="send_push",
            tenant_id="tenant-sec",
            entity_id="job-55",
            correlation_id="corr-sec-2",
            raise_error=True,
        )
    assert raised_exc.value.category == IntegrationErrorCategory.TIMEOUT
    assert raised_exc.value.internal_diagnostics["exception_type"] == "TimeoutError"


def test_notification_and_communication_integration_preserve_existing_contracts_and_standardize(monkeypatch):
    # 1. Notification provider failure handler carries standardized error_category without breaking legacy keys
    notif_res = handle_provider_failures(
        db=None,
        provider="TWILIO",
        channel="sms",
        tenant_id="tenant-a",
        job_id="777",
        correlation_id="corr-notif-err",
        status_code=429,
        error_message="Too many requests ?token=TwilioSecretABC123",
    )
    assert notif_res["status"] == "HANDLED"
    assert notif_res["failure_path"] == "RETRY_OR_TERMINAL_FAILURE"
    assert notif_res["category"] == "rate_limit"
    assert notif_res["error_category"] == "RATE_LIMIT"
    assert notif_res["job_state_preserved"] is True
    assert notif_res["tenant_id"] == "tenant-a"
    assert notif_res["correlation_id"] == "corr-notif-err"
    assert "TwilioSecretABC123" not in str(notif_res)

    # 2. AI CommunicationIntegration raises CommunicationIntegrationError (subclass of IntegrationError)
    mock_session = MagicMock()

    class _FailingService:
        def __init__(self, db, tenant_id=None, redis_client=None):
            pass

        def generate(self, *, context):
            raise TimeoutError("Groq provider timeout auth_token=GroqSecret999")

    async def _fake_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(comm_mod.asyncio, "to_thread", _fake_to_thread)

    integ = CommunicationIntegration(
        session_factory=lambda: mock_session,
        redis_client=None,
        service_factory=_FailingService,
    )
    event = SimpleNamespace(
        job_id="888",
        tenant_id="tenant-ai",
        to_status="EN_ROUTE",
        job_title="AC Service",
        technician_name="Arjun",
        customer_id="cust-1",
        customer_name="Priya",
        eta="14 mins",
    )
    token = correlation_id_ctx.set("corr-ai-err")
    try:
        with pytest.raises(CommunicationIntegrationError) as comm_exc:
            _run_sync(
                integ.generate(
                    event=event,
                    recipient_type="customer",
                    channel="sms",
                    notification_type="en_route",
                )
            )
    finally:
        correlation_id_ctx.reset(token)

    err = comm_exc.value
    assert isinstance(err, IntegrationError)
    assert err.failure_category == "timeout"
    assert err.category == IntegrationErrorCategory.TIMEOUT
    assert err.provider == "ai_communication"
    assert err.operation == "generate"
    assert err.tenant_id == "tenant-ai"
    assert err.entity_id == "888"
    assert err.correlation_id == "corr-ai-err"
    assert "GroqSecret999" not in str(err.internal_diagnostics)
    assert "GroqSecret999" not in str(err.to_public_dict())
    mock_session.close.assert_called_once()
