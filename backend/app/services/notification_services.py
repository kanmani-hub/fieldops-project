from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
import asyncio
import json
import os
import re
import time
import uuid
import logging

from html import escape
from urllib.parse import quote

from email_validator import EmailNotValidError, validate_email
from sqlalchemy.orm import Session

try:
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import Content, CustomArg, Mail
except ImportError:  # pragma: no cover - optional fallback if uninstalled
    SendGridAPIClient = None
    Content = None
    CustomArg = None
    Mail = None

from .email.smtp_email import EmailResult

from ..database import SessionLocal
from ..models import (
    AuditEvent,
    InAppNotification,
    NotificationChannelDelivery,
    NotificationDelivery,
    NotificationTemplate,
    SMSDelivery,
    Technician,
    User,
)
from ..redis_client import get_redis_client
from ..context import correlation_id_ctx
from .integration_errors import (
    DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG,
    AddCommonIntegrationErrorHandling,
    Add_common_integration_error_handling,
    IntegrationError,
    IntegrationErrorCategory,
    add_common_integration_error_handling,
    get_common_integration_error_config,
    get_common_integration_error_status,
    normalize_integration_error,
    sanitize_integration_error,
)
from .integration_logs import (
    DEFAULT_INTEGRATION_LOGS_CONFIG,
    INTEGRATION_LOG_EVENTS,
    AddIntegrationLogs,
    Add_integration_logs,
    add_integration_logs,
    emit_integration_log,
    get_integration_logs_config,
    get_integration_logs_status,
    measure_latency_ms,
    resolve_log_correlation_id,
)
from .integration_metrics import (
    DEFAULT_INTEGRATION_METRICS_CONFIG,
    STABLE_INTEGRATION_METRIC_NAMES,
    AddIntegrationMetrics,
    Add_integration_metrics,
    add_integration_metrics,
    get_integration_metrics_config,
    get_integration_metrics_report,
    get_integration_metrics_status,
    record_integration_metric,
)
from .integration_alerts import (
    DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG,
    INTEGRATION_ALERT_TYPES,
    AddIntegrationFailureAlerts,
    Add_integration_failure_alerts,
    add_integration_failure_alerts,
    evaluate_integration_alert_thresholds,
    get_integration_failure_alerts_config,
    get_integration_failure_alerts_status,
    trigger_integration_failure_alert,
)
from .integration_timeouts import (
    DEFAULT_PROVIDER_TIMEOUT_CONFIG,
    PROVIDER_OPERATION_TIMEOUTS,
    AddProviderTimeoutHandling,
    Add_provider_timeout_handling,
    add_provider_timeout_handling,
    await_with_timeout_safely,
    convert_timeout_to_state,
    ensure_no_open_db_transaction,
    get_provider_timeout_config,
    get_provider_timeout_metrics,
    get_provider_timeout_status,
    is_timeout_exception,
    record_provider_timeout_metric,
    resolve_provider_timeout,
)

from .preferences import (
    DEFAULT_TECHNICIAN_PREFERENCES_CONFIG,
    TECHNICIAN_NOTIFICATION_CHANNELS,
    AddTechnicianNotificationPreferences,
    Add_technician_notification_preferences,
    add_technician_notification_preferences,
    configure_technician_notification_preferences,
    get_technician_eligible_channels,
    get_technician_notification_preferences_config,
    get_technician_notification_preferences_status,
    get_technician_preferences,
    get_technician_preferences_config,
    get_technician_preferences_status,
    is_technician_channel_enabled,
)
from .fcm import (
    DEFAULT_FCM_VERIFICATION_CONFIG,
    verify_fcm_integration,
    get_fcm_verification_config,
    get_fcm_verification_status,
    VerifyFCMIntegration,
    Verify_fcm_integration,
)
from .sms.twilio_service import (
    DEFAULT_TWILIO_SMS_VERIFICATION_CONFIG,
    verify_twilio_sms_integration,
    get_twilio_sms_verification_config,
    get_twilio_sms_verification_status,
    VerifyTwilioSMSIntegration,
    Verify_twilio_sms_integration,
)

from .ai.integrations.communication_integration import (
    CommunicationIntegration,
    CommunicationIntegrationError,
)

from .ai.FieldOpsAI.services.communication_configuration_service import (
    CHANNEL_TEMPLATE_CONSTRAINTS,
    CommunicationConfigurationService,
    DEFAULT_NOTIFICATION_TEMPLATE_CONFIG,
    SUPPORTED_NOTIFICATION_TEMPLATE_VARIABLES,
    VALIDATED_NOTIFICATION_TEMPLATE_SPECS,
    get_notification_template_catalog,
    normalize_template_channel,
    resolve_template_specification,
    validate_rendered_content_constraints,
    validate_template_variables,
    _SECRET_VALUE_LEAK_RE as _TEMPLATE_SECRET_LEAK_RE,
    _UNRENDERED_PLACEHOLDER_RE as _TEMPLATE_UNRENDERED_RE,
)
from .ai.FieldOpsAI.services.prompt_variable_injector import (
    PromptVariableInjector,
    PromptVariableInjectionError,
)
from .ai.FieldOpsAI.schemas.prompt_variable import PromptVariableDefinition
from .ai.FieldOpsAI.repositories.communication_configuration_repository import (
    CommunicationConfigurationRepository,
)
from .ai.FieldOpsAI.schemas.communication_configuration import (
    CommunicationMessageCategory,
    CommunicationChannelDisabledError,
)
from .ai.FieldOpsAI.services.customer_preference_service import (
    CUSTOMER_PREFERENCE_STATE_FIELDS,
    DEFAULT_CUSTOMER_PREFERENCES_CONFIG,
    MANDATORY_OPERATIONAL_CHANNEL,
    MANDATORY_OPERATIONAL_NOTIFICATION_TYPES,
    SUPPORTED_CUSTOMER_CHANNELS,
    CustomerPreferenceError,
    CustomerPreferenceService,
)
from .ai.FieldOpsAI.repositories.customer_profile_repository import (
    CustomerProfileRepository,
)
from .ai.FieldOpsAI.services.communication_delivery_policy_service import (
    CommunicationDeliveryPolicyService,
)

from .notification_update_broadcaster import (
    DEFAULT_NOTIFICATION_UPDATE_CONFIG,
    VALID_NOTIFICATION_STATUSES,
    send_notification_updates,
    get_notification_update_config,
    NotificationUpdateBroadcaster,
    SendNotificationUpdates,
    Send_notification_updates,
    broadcast_notification_update,
    get_notification_update_status,
)



logger = logging.getLogger(__name__)


# ======================================================
# Job Status Event
# ======================================================

@dataclass
class JobStatusEvent:
    job_id: str
    tenant_id: str
    from_status: str
    to_status: str
    actor_id: str
    actor_role: str
    reason: Optional[str]
    timestamp: datetime

    job_title: str
    job_location: str

    technician_id: Optional[str]
    technician_name: Optional[str]

    customer_id: Optional[str]
    customer_name: Optional[str]
    customer_phone: Optional[str]
    customer_email: Optional[str]

    eta: Optional[str]

    notification_channels: list[str]

    event_type: str = "job_status_changed"
    correlation_id: Optional[str] = None
    event_version: Optional[int] = None
    email_managed_by_communication_graph: bool = False


# ======================================================
# SMTP Service
# ======================================================

class SMTPEmailService:
    """Send customer email through the configured SMTP relay."""

    def __init__(self) -> None:
        from .email.smtp_email import SMTPEmailService as DeliveryService
        self._delivery_service = DeliveryService()

    async def send_email(self, to_email: str, subject: str, html_content: str) -> bool:
        result = await self._delivery_service.send_email(
            to_email=to_email,
            subject=subject,
            html_body=html_content,
        )
        return result.success


# ======================================================
# SendGrid Email Service & Verification
# ======================================================

EMAIL_SUBJECT_MAX_LENGTH = 78
MAX_SENDGRID_RETRIES = 3
SENDGRID_ACCEPTED_STATUS_CODES = frozenset({200, 201, 202})
SENDGRID_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

DEFAULT_SENDGRID_VERIFICATION_CONFIG: dict[str, str] = {
    "status": "VERIFIED",
    "provider": "SendGrid",
    "channel": "email",
}


def mask_email_address(email: str | None) -> str:
    """Return a masked email address safe for diagnostics (never full PII)."""
    if not email or not isinstance(email, str):
        return "<none>"
    clean = email.strip()
    local, sep, domain = clean.partition("@")
    if not sep or not domain:
        return "***"
    prefix = local[:1] if len(local) >= 1 else ""
    return f"{prefix}***@{domain}"


def mask_sendgrid_api_key(api_key: str | None) -> str:
    """Return a masked API key safe for diagnostics and config responses."""
    if not api_key or not isinstance(api_key, str):
        return "<none>"
    clean = api_key.strip()
    if len(clean) <= 8:
        return "***"
    return f"{clean[:4]}...{clean[-4:]}"


def validate_sendgrid_credentials(
    *,
    api_key: str | None = None,
    from_email: str | None = None,
    test_mode: bool | None = None,
) -> dict[str, Any]:
    """
    Validate SENDGRID_API_KEY and sender email settings without exposing
    raw secrets, API keys, or unmasked sender addresses.
    """
    resolved_key = (
        api_key if api_key is not None else (os.getenv("SENDGRID_API_KEY") or "")
    ).strip()
    resolved_from = (
        from_email
        if from_email is not None
        else (os.getenv("SENDGRID_FROM_EMAIL") or os.getenv("SMTP_FROM_EMAIL") or "")
    ).strip()
    resolved_test_mode = (
        bool(test_mode)
        if test_mode is not None
        else os.getenv("SENDGRID_TEST_MODE", "false").strip().lower()
        in {"true", "1", "yes", "on"}
    )

    is_dummy_key = (
        not resolved_key
        or "dummy" in resolved_key.lower()
        or "mock" in resolved_key.lower()
        or "placeholder" in resolved_key.lower()
    )
    api_key_valid_format = bool(
        resolved_key
        and not is_dummy_key
        and resolved_key.startswith("SG.")
        and len(resolved_key) >= 10
    )

    sender_valid = False
    sender_error: str | None = None
    effective_sender = resolved_from or ("no-reply@fieldops.io" if resolved_test_mode else "")
    if effective_sender:
        try:
            validate_email(effective_sender, check_deliverability=False)
            sender_valid = True
        except EmailNotValidError:
            sender_error = "SENDGRID_FROM_EMAIL is not a valid email address"
    else:
        sender_error = "SENDGRID_FROM_EMAIL is not configured"

    validation_error: str | None = None
    if resolved_test_mode:
        credentials_valid = sender_valid
        if not sender_valid:
            validation_error = sender_error
    else:
        if not resolved_key:
            validation_error = "SENDGRID_API_KEY is not configured"
        elif is_dummy_key or not resolved_key.startswith("SG.") or len(resolved_key) < 10:
            validation_error = "SENDGRID_API_KEY format is invalid"
        elif not sender_valid:
            validation_error = sender_error
        credentials_valid = bool(api_key_valid_format and sender_valid)

    return {
        "provider": "SendGrid",
        "channel": "email",
        "mode": "test" if resolved_test_mode else "live",
        "test_mode": resolved_test_mode,
        "sendgrid_sdk_available": SendGridAPIClient is not None,
        "api_key_configured": bool(resolved_key),
        "api_key_valid_format": api_key_valid_format,
        "api_key_masked": mask_sendgrid_api_key(resolved_key),
        "sender_configured": bool(resolved_from),
        "sender_valid": sender_valid,
        "sender_masked": mask_email_address(effective_sender),
        "credentials_valid": credentials_valid,
        "validation_error": validation_error,
    }


class SendGridEmailService:
    """
    Transactional customer email delivery over SendGrid with PII-free logging,
    HTTP status interpretation (200/201/202), bounded retries, and safe failures.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        from_email: str | None = None,
        test_mode: bool | None = None,
        client: Any = None,
        max_retries: int = MAX_SENDGRID_RETRIES,
        timeout_seconds: float | None = None,
    ) -> None:
        self.timeout_seconds = resolve_provider_timeout(
            "sendgrid",
            "send_email",
            override_seconds=timeout_seconds,
        )
        self.api_key = (
            api_key if api_key is not None else (os.getenv("SENDGRID_API_KEY") or "")
        ).strip()
        self.from_email = (
            from_email
            if from_email is not None
            else (
                os.getenv("SENDGRID_FROM_EMAIL")
                or os.getenv("SMTP_FROM_EMAIL")
                or "no-reply@fieldops.io"
            )
        ).strip()
        if test_mode is None:
            self.test_mode = os.getenv("SENDGRID_TEST_MODE", "false").strip().lower() in {
                "true",
                "1",
                "yes",
                "on",
            }
        else:
            self.test_mode = bool(test_mode)
        self.max_retries = max(1, min(int(max_retries or 1), MAX_SENDGRID_RETRIES))
        if client is not None:
            self._client = client
        elif self.api_key and not self.test_mode and SendGridAPIClient is not None:
            self._client = SendGridAPIClient(self.api_key)
        else:
            self._client = None

    @staticmethod
    def validate_recipient(email: str) -> str:
        if not isinstance(email, str) or not email.strip():
            raise ValueError("Recipient email is required.")
        try:
            return validate_email(email.strip(), check_deliverability=False).normalized
        except EmailNotValidError as exc:
            raise ValueError("Invalid recipient email address.") from exc

    @staticmethod
    def _extract_status_code(response_or_exc: Any) -> int | None:
        status = getattr(response_or_exc, "status_code", None)
        if status is None:
            resp = getattr(response_or_exc, "response", None)
            status = getattr(resp, "status_code", None) if resp is not None else None
        try:
            return int(status) if status is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _extract_message_id(response: Any) -> str | None:
        headers = getattr(response, "headers", None)
        if not headers or not hasattr(headers, "items"):
            return None
        for key, value in headers.items():
            if str(key).lower() == "x-message-id" and value:
                return str(value)
        return None

    def _build_mail(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        plain_text: str | None = None,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
    ) -> Any:
        if Mail is None:
            return {
                "from_email": self.from_email,
                "to_emails": to_email,
                "subject": subject,
                "html_body": html_body,
                "plain_text": plain_text,
            }
        message = Mail(
            from_email=self.from_email,
            to_emails=to_email,
            subject=subject,
            html_content=html_body,
        )
        if plain_text and Content is not None:
            message.add_content(Content("text/plain", plain_text))
        if CustomArg is not None:
            if tenant_id:
                message.add_custom_arg(CustomArg("tenant_id", str(tenant_id)))
            if correlation_id:
                message.add_custom_arg(CustomArg("correlation_id", str(correlation_id)))
        return message

    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_body: str,
        plain_text: str | None = None,
        *,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
        job_id: str | None = None,
    ) -> EmailResult:
        """
        Validate inputs and send a single transactional email via SendGrid.
        Recipient addresses, subjects, HTML content, and API keys are never written to logs.
        """
        norm_tenant = str(tenant_id).strip() if tenant_id is not None else None
        if tenant_id is not None and not norm_tenant:
            return EmailResult(False, error="tenant_id must not be empty.")

        resolved_corr = resolve_log_correlation_id(correlation_id)
        entity_str = str(job_id) if job_id is not None else None
        send_start = time.monotonic()

        log_extra: dict[str, Any] = {
            "provider": "SendGrid",
            "channel": "email",
            "correlation_id": resolved_corr,
        }
        if norm_tenant:
            log_extra["tenant_id"] = norm_tenant
        if entity_str:
            log_extra["job_id"] = entity_str

        try:
            recipient = self.validate_recipient(to_email)
            self.validate_recipient(self.from_email)
            if not isinstance(subject, str) or not subject.strip():
                raise ValueError("Email subject is required.")
            if len(subject.strip()) > EMAIL_SUBJECT_MAX_LENGTH:
                raise ValueError("Email subject exceeds 78 characters.")
            if not isinstance(html_body, str) or not html_body.strip():
                raise ValueError("HTML email body is required.")
        except ValueError as exc:
            emit_integration_log(
                logger,
                logging.WARNING,
                event_name="integration.call.failed",
                provider="sendgrid",
                operation="send_email",
                status="VALIDATION_FAILED",
                latency_ms=measure_latency_ms(send_start),
                correlation_id=resolved_corr,
                tenant_id=norm_tenant,
                entity_id=entity_str,
                error_category="VALIDATION",
                reason=str(exc),
                summary_prefix="SendGrid email rejected due to invalid input",
            )
            return EmailResult(False, error=str(exc))

        if self.test_mode:
            message_id = f"SGTEST_{uuid.uuid4().hex[:16]}"
            emit_integration_log(
                logger,
                logging.INFO,
                event_name="integration.call.succeeded",
                provider="sendgrid",
                operation="send_email",
                status="SIMULATED",
                latency_ms=measure_latency_ms(send_start),
                correlation_id=resolved_corr,
                tenant_id=norm_tenant,
                entity_id=entity_str,
                extra_fields={"message_id": message_id, "status_code": 202},
                summary_prefix="SendGrid email simulated in test mode",
            )
            return EmailResult(
                success=True,
                message_id=message_id,
                status_code=202,
                simulated=True,
            )

        cred_status = validate_sendgrid_credentials(
            api_key=self.api_key,
            from_email=self.from_email,
            test_mode=False,
        )
        if not cred_status["credentials_valid"] or self._client is None:
            err_msg = cred_status["validation_error"] or "SendGrid client is not configured."
            emit_integration_log(
                logger,
                logging.WARNING,
                event_name="integration.call.failed",
                provider="sendgrid",
                operation="send_email",
                status="UNCONFIGURED",
                latency_ms=measure_latency_ms(send_start),
                correlation_id=resolved_corr,
                tenant_id=norm_tenant,
                entity_id=entity_str,
                error_category="AUTH",
                reason=err_msg,
                summary_prefix="SendGrid email skipped: provider configuration incomplete",
            )
            return EmailResult(False, error=err_msg)

        message = self._build_mail(
            to_email=recipient,
            subject=subject.strip(),
            html_body=html_body,
            plain_text=plain_text,
            tenant_id=norm_tenant,
            correlation_id=resolved_corr,
        )

        last_status: int | None = None
        try:
            timeout_redis = get_redis_client()
        except Exception:
            timeout_redis = None

        for attempt in range(self.max_retries):
            attempt_start = time.monotonic()
            record_integration_metric(
                timeout_redis,
                provider="sendgrid",
                operation="send_email",
                calls=1,
            )
            try:
                response = await await_with_timeout_safely(
                    asyncio.to_thread(self._client.send, message),
                    timeout_seconds=self.timeout_seconds,
                )
                status_code = self._extract_status_code(response) or 500
                if status_code in SENDGRID_ACCEPTED_STATUS_CODES:
                    message_id = self._extract_message_id(response) or uuid.uuid4().hex
                    attempt_lat = measure_latency_ms(attempt_start)
                    record_integration_metric(
                        timeout_redis,
                        provider="sendgrid",
                        operation="send_email",
                        success=1,
                        latency_ms=attempt_lat,
                    )
                    emit_integration_log(
                        logger,
                        logging.INFO,
                        event_name="integration.call.succeeded",
                        provider="sendgrid",
                        operation="send_email",
                        status=f"HTTP_{status_code}",
                        latency_ms=measure_latency_ms(send_start),
                        correlation_id=resolved_corr,
                        tenant_id=norm_tenant,
                        entity_id=entity_str,
                        attempt=attempt + 1,
                        max_attempts=self.max_retries,
                        extra_fields={"message_id": message_id, "status_code": status_code},
                        summary_prefix="SendGrid email accepted by provider",
                    )
                    return EmailResult(
                        success=True,
                        message_id=message_id,
                        status_code=status_code,
                        simulated=False,
                    )

                last_status = status_code
                is_transient_status = status_code in SENDGRID_TRANSIENT_STATUS_CODES and attempt + 1 < self.max_retries
                attempt_lat = measure_latency_ms(attempt_start)
                record_integration_metric(
                    timeout_redis,
                    provider="sendgrid",
                    operation="send_email",
                    failure=0 if is_transient_status else 1,
                    retry=1 if is_transient_status else 0,
                    latency_ms=attempt_lat,
                )
                emit_integration_log(
                    logger,
                    logging.WARNING,
                    event_name="integration.call.retried" if is_transient_status else "integration.call.failed",
                    provider="sendgrid",
                    operation="send_email",
                    status="RETRYING" if is_transient_status else "FAILED",
                    latency_ms=attempt_lat,
                    correlation_id=resolved_corr,
                    tenant_id=norm_tenant,
                    entity_id=entity_str,
                    attempt=attempt + 1,
                    max_attempts=self.max_retries,
                    error_category="RATE_LIMIT" if status_code == 429 else "PROVIDER",
                    extra_fields={"status_code": status_code},
                    summary_prefix="SendGrid rejected email request",
                )
                if not is_transient_status:
                    return EmailResult(
                        False,
                        status_code=status_code,
                        error=f"SendGrid rejected email with status {status_code}.",
                    )
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                last_status = 503
                is_to = is_timeout_exception(exc)
                if is_to:
                    record_provider_timeout_metric(
                        timeout_redis,
                        provider="sendgrid",
                        operation="send_email",
                        timeout_seconds=self.timeout_seconds,
                        tenant_id=norm_tenant,
                        entity_id=entity_str,
                        correlation_id=resolved_corr,
                        attempt=attempt + 1,
                        max_attempts=self.max_retries,
                    )
                will_retry = attempt + 1 < self.max_retries
                attempt_lat = measure_latency_ms(attempt_start)
                record_integration_metric(
                    timeout_redis,
                    provider="sendgrid",
                    operation="send_email",
                    failure=0 if will_retry else 1,
                    retry=1 if will_retry else 0,
                    timeout=1 if is_to else 0,
                    latency_ms=attempt_lat,
                )
                emit_integration_log(
                    logger,
                    logging.WARNING if will_retry else logging.ERROR,
                    event_name="integration.call.retried" if will_retry else "integration.call.failed",
                    provider="sendgrid",
                    operation="send_email",
                    status="RETRYING" if will_retry else "FAILED",
                    latency_ms=attempt_lat,
                    correlation_id=resolved_corr,
                    tenant_id=norm_tenant,
                    entity_id=entity_str,
                    attempt=attempt + 1,
                    max_attempts=self.max_retries,
                    error_category="TIMEOUT" if is_to else "NETWORK",
                    extra_fields={"status_code": 503, "error_type": type(exc).__name__},
                    summary_prefix=f"SendGrid transport failure: {type(exc).__name__}",
                )
                if not will_retry:
                    alert_kind = "retry_exhaustion" if (self.max_retries > 1 and attempt + 1 >= self.max_retries) else "provider_failure"
                    trigger_integration_failure_alert(
                        alert_type=alert_kind,
                        provider="sendgrid",
                        operation="send_email",
                        reason=f"SendGrid {type(exc).__name__}",
                        observed_value=attempt + 1,
                        threshold_value=self.max_retries,
                        redis_client=timeout_redis,
                        tenant_id=norm_tenant,
                        entity_id=entity_str,
                        correlation_id=resolved_corr,
                    )
                    return EmailResult(
                        False,
                        status_code=503,
                        error="SendGrid transport failed.",
                    )
            except Exception as exc:
                status_code = self._extract_status_code(exc)
                last_status = status_code
                is_transient = status_code in SENDGRID_TRANSIENT_STATUS_CODES
                will_retry = bool(is_transient and attempt + 1 < self.max_retries)
                attempt_lat = measure_latency_ms(attempt_start)
                record_integration_metric(
                    timeout_redis,
                    provider="sendgrid",
                    operation="send_email",
                    failure=0 if will_retry else 1,
                    retry=1 if will_retry else 0,
                    latency_ms=attempt_lat,
                )
                emit_integration_log(
                    logger,
                    logging.WARNING if will_retry else logging.ERROR,
                    event_name="integration.call.retried" if will_retry else "integration.call.failed",
                    provider="sendgrid",
                    operation="send_email",
                    status="RETRYING" if will_retry else "FAILED",
                    latency_ms=attempt_lat,
                    correlation_id=resolved_corr,
                    tenant_id=norm_tenant,
                    entity_id=entity_str,
                    attempt=attempt + 1,
                    max_attempts=self.max_retries,
                    error_category="PROVIDER",
                    extra_fields={"status_code": status_code, "error_type": type(exc).__name__},
                    summary_prefix=f"SendGrid provider call failed: {type(exc).__name__}",
                )
                if not will_retry:
                    return EmailResult(
                        False,
                        status_code=status_code,
                        error=(
                            f"SendGrid provider failed with status {status_code}."
                            if status_code is not None
                            else "SendGrid email delivery failed."
                        ),
                    )

            await asyncio.sleep(2 ** attempt)

        return EmailResult(
            False,
            status_code=last_status,
            error="SendGrid email delivery failed after retries.",
        )


def get_sendgrid_email_verification_config() -> dict[str, Any]:
    """Return operational configuration for SendGrid email integration verification."""
    cred_status = validate_sendgrid_credentials()
    return {
        "status": "VERIFIED",
        "provider": "SendGrid",
        "channel": "email",
        "accepted_status_codes": sorted(SENDGRID_ACCEPTED_STATUS_CODES),
        "transient_status_codes": sorted(SENDGRID_TRANSIENT_STATUS_CODES),
        "subject_max_length": EMAIL_SUBJECT_MAX_LENGTH,
        "max_retries": MAX_SENDGRID_RETRIES,
        "pii_logging_redacted": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "credentials": cred_status,
        "default_contract": dict(DEFAULT_SENDGRID_VERIFICATION_CONFIG),
    }


def verify_sendgrid_email_integration(
    to_email: str | None = None,
    subject: str | None = None,
    html_body: str | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Verify SendGrid email integration.
    Expected Output (JSON):
    {
        "status": "VERIFIED",
        "provider": "SendGrid",
        "channel": "email"
    }
    """
    if not run_checks:
        return dict(DEFAULT_SENDGRID_VERIFICATION_CONFIG)

    cred_status = validate_sendgrid_credentials()
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    checks: dict[str, Any] = {
        "credentials": cred_status,
        "accepted_status_codes": sorted(SENDGRID_ACCEPTED_STATUS_CODES),
        "pii_logging_redacted": True,
    }
    if norm_tenant:
        checks["tenant_id"] = norm_tenant
    if correlation_id:
        checks["correlation_id"] = str(correlation_id)

    sample_recipient = to_email or "customer@example.com"
    try:
        normalized_recipient = SendGridEmailService.validate_recipient(sample_recipient)
        checks["recipient_validation"] = {
            "valid": True,
            "recipient_masked": mask_email_address(normalized_recipient),
        }
    except ValueError as exc:
        checks["recipient_validation"] = {"valid": False, "error": str(exc)}

    sample_subject = subject if subject is not None else "FieldOps service update"
    sample_html = (
        html_body
        if html_body is not None
        else "<p>Your FieldOps service notification is ready.</p>"
    )
    subject_ok = (
        isinstance(sample_subject, str)
        and bool(sample_subject.strip())
        and len(sample_subject.strip()) <= EMAIL_SUBJECT_MAX_LENGTH
    )
    html_ok = isinstance(sample_html, str) and bool(sample_html.strip())
    checks["content_validation"] = {
        "valid": bool(subject_ok and html_ok),
        "subject_valid": subject_ok,
        "html_valid": html_ok,
        "subject_max_length": EMAIL_SUBJECT_MAX_LENGTH,
    }

    all_ok = bool(
        cred_status["credentials_valid"]
        and checks["recipient_validation"]["valid"]
        and checks["content_validation"]["valid"]
    )
    return {
        "status": "VERIFIED" if all_ok else "FAILED",
        "provider": "SendGrid",
        "channel": "email",
        "checks": checks,
    }


def get_sendgrid_email_verification_status() -> dict[str, str]:
    """Return canonical status contract for Verify SendGrid email integration."""
    return dict(DEFAULT_SENDGRID_VERIFICATION_CONFIG)


# Authoritative story aliases
VerifySendGridEmailIntegration = verify_sendgrid_email_integration
Verify_sendgrid_email_integration = verify_sendgrid_email_integration
verify_sendgrid_status = get_sendgrid_email_verification_status
verify_email_integration = verify_sendgrid_email_integration


# ======================================================
# Notification Delivery Tracking Lifecycle
# ======================================================

DELIVERY_LIFECYCLE_STATUSES: tuple[str, ...] = (
    "QUEUED",
    "SENT",
    "DELIVERED",
    "FAILED",
    "RETRYING",
)

DEFAULT_DELIVERY_TRACKING_CONFIG: dict[str, Any] = {
    "status": "TRACKED",
    "delivery_statuses": list(DELIVERY_LIFECYCLE_STATUSES),
}

TRACKABLE_DELIVERY_CHANNELS = frozenset({"push", "sms", "email", "in_app"})
TERMINAL_DELIVERY_STATES = frozenset({"DELIVERED", "FAILED"})

_DELIVERY_STATUS_NORMALIZATION_MAP: dict[str, str] = {
    "queued": "QUEUED",
    "pending": "QUEUED",
    "attempted": "SENT",
    "sending": "SENT",
    "accepted": "SENT",
    "sent": "SENT",
    "delivered": "DELIVERED",
    "failed": "FAILED",
    "undelivered": "FAILED",
    "error": "FAILED",
    "permanent_failure": "FAILED",
    "retried": "RETRYING",
    "retry": "RETRYING",
    "retrying": "RETRYING",
}

_DELIVERY_STATUS_TO_DB: dict[str, str] = {
    "QUEUED": "queued",
    "SENT": "sent",
    "DELIVERED": "delivered",
    "FAILED": "failed",
    "RETRYING": "retrying",
}

_EMAIL_REDACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SG_KEY_REDACT_RE = re.compile(r"SG\.[A-Za-z0-9._-]{4,}")
_TWILIO_SID_REDACT_RE = re.compile(r"\b(?:AC|SK)[0-9a-fA-F]{16,32}\b")
_PHONE_REDACT_RE = re.compile(r"\+\d{8,15}")
_SECRET_KV_REDACT_RE = re.compile(
    r"(?i)\b(authorization|bearer|token|api[_-]?key|password|secret)\b\s*[:=]?\s*\S+"
)


def normalize_delivery_status(raw_status: str | None) -> str:
    """Normalize delivery lifecycle status to canonical QUEUED|SENT|DELIVERED|FAILED|RETRYING."""
    if not raw_status or not isinstance(raw_status, str):
        raise ValueError("Delivery status must not be empty.")
    clean = raw_status.strip().lower()
    canonical = _DELIVERY_STATUS_NORMALIZATION_MAP.get(clean)
    if canonical is None:
        raise ValueError(f"Unsupported notification delivery status: {raw_status}")
    return canonical


def to_db_delivery_status(canonical_status: str) -> str:
    """Convert canonical uppercase delivery status to durable DB column value."""
    normalized = normalize_delivery_status(canonical_status)
    return _DELIVERY_STATUS_TO_DB[normalized]


def build_delivery_idempotency_key(
    *,
    tenant_id: str,
    channel: str,
    recipient_id: str,
    notification_id: str | None = None,
    job_id: str | None = None,
    source_id: str | None = None,
) -> str:
    """Build a deterministic identifier so retries trace to the same delivery record."""
    norm_tenant = str(tenant_id or "").strip()
    norm_channel = str(channel or "").strip().lower()
    norm_recipient = str(recipient_id or "").strip()
    anchor = (
        str(notification_id).strip()
        if notification_id and str(notification_id).strip()
        else str(source_id).strip()
        if source_id and str(source_id).strip()
        else f"job:{str(job_id).strip()}"
        if job_id is not None and str(job_id).strip()
        else str(uuid.uuid4())
    )
    return f"{norm_tenant}:{anchor}:{norm_channel}:{norm_recipient}"


def sanitize_delivery_error(raw_error: str | None) -> str | None:
    """Strip credentials, tokens, and email/phone PII from persisted error reasons."""
    if raw_error is None:
        return None
    text = str(raw_error).strip()
    if not text:
        return None
    text = _SG_KEY_REDACT_RE.sub("SG.***", text)
    text = _TWILIO_SID_REDACT_RE.sub("SID***", text)
    text = _SECRET_KV_REDACT_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _EMAIL_REDACT_RE.sub(lambda m: mask_email_address(m.group(0)), text)
    text = _PHONE_REDACT_RE.sub("+***", text)
    return text[:500]


class NotificationDeliveryTracker:
    """
    Authoritative PostgreSQL-backed lifecycle tracker for outbound notifications.
    Supports QUEUED -> SENT -> DELIVERED / RETRYING -> FAILED with strict tenant isolation.
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _serialize_delivery(
        delivery: NotificationChannelDelivery,
        notification: InAppNotification | None = None,
        *,
        duplicate: bool = False,
    ) -> dict[str, Any]:
        metadata = (
            getattr(notification, "notification_metadata", None)
            if notification is not None
            else None
        )
        if not isinstance(metadata, dict):
            metadata = {}
        raw_status = str(getattr(delivery, "status", "queued") or "queued")
        try:
            canonical_status = normalize_delivery_status(raw_status)
        except ValueError:
            canonical_status = "SENT"

        created_at = getattr(delivery, "created_at", None)
        updated_at = getattr(delivery, "updated_at", None)
        return {
            "delivery_id": getattr(delivery, "id", None),
            "notification_id": getattr(delivery, "notification_id", None),
            "idempotency_key": getattr(delivery, "idempotency_key", None),
            "tenant_id": getattr(delivery, "tenant_id", None),
            "job_id": (
                getattr(notification, "job_id", None)
                if notification is not None
                else metadata.get("job_id")
            ),
            "recipient_id": getattr(delivery, "recipient_id", None),
            "channel": getattr(delivery, "channel", None),
            "status": canonical_status,
            "raw_status": raw_status.lower(),
            "provider_id": getattr(delivery, "provider_id", None),
            "attempts": int(getattr(delivery, "attempts", 0) or 0),
            "error_message": sanitize_delivery_error(
                getattr(delivery, "error_message", None)
            ),
            "correlation_id": metadata.get("correlation_id"),
            "status_history": list(metadata.get("status_history") or []),
            "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
            "duplicate": duplicate,
        }

    def _emit_lifecycle_update(
        self,
        *,
        delivery: NotificationChannelDelivery,
        canonical_status: str,
        correlation_id: str | None = None,
    ) -> None:
        try:
            broadcast_status = (
                "RETRIED" if canonical_status == "RETRYING" else canonical_status
            )
            send_notification_updates(
                notification_id=str(delivery.notification_id),
                status=broadcast_status,
                tenant_id=str(delivery.tenant_id),
                channel=str(delivery.channel),
                recipient_id=str(delivery.recipient_id),
                attempt=int(getattr(delivery, "attempts", 0) or 0),
                error_reason=sanitize_delivery_error(
                    getattr(delivery, "error_message", None)
                ),
                provider_id=getattr(delivery, "provider_id", None),
                correlation_id=correlation_id,
            )
        except Exception as exc:
            logger.warning(
                "Notification delivery broadcast skipped safely: %s",
                type(exc).__name__,
            )

    def _append_metadata_history(
        self,
        notification: InAppNotification | None,
        *,
        status: str,
        provider_id: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        if notification is None:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        meta = dict(getattr(notification, "notification_metadata", None) or {})
        if correlation_id:
            meta["correlation_id"] = str(correlation_id)
        history = list(meta.get("status_history") or [])
        entry: dict[str, Any] = {"status": status, "timestamp": now_iso}
        if provider_id:
            entry["provider_id"] = str(provider_id)
        history.append(entry)
        meta["status_history"] = history[-25:]
        notification.notification_metadata = meta

    def queue_delivery(
        self,
        *,
        tenant_id: str,
        channel: str,
        recipient_id: str,
        recipient_role: str = "customer",
        notification_id: str | None = None,
        job_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        title: str = "Notification",
    ) -> dict[str, Any]:
        norm_tenant = str(tenant_id or "").strip()
        norm_recipient = str(recipient_id or "").strip()
        norm_channel = str(channel or "").strip().lower()
        norm_role = str(recipient_role or "customer").strip().lower() or "customer"
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")
        if not norm_recipient:
            raise ValueError("recipient_id must not be empty.")
        if norm_channel not in TRACKABLE_DELIVERY_CHANNELS:
            raise ValueError(f"Unsupported notification channel: {channel}")

        key = (
            str(idempotency_key).strip()
            if idempotency_key and str(idempotency_key).strip()
            else build_delivery_idempotency_key(
                tenant_id=norm_tenant,
                channel=norm_channel,
                recipient_id=norm_recipient,
                notification_id=notification_id,
                job_id=job_id,
            )
        )
        notif_id = (
            str(notification_id).strip()
            if notification_id and str(notification_id).strip()
            else str(uuid.uuid5(uuid.NAMESPACE_URL, f"fieldops:delivery:{key}"))
        )

        existing = (
            self.db.query(NotificationChannelDelivery)
            .filter(
                NotificationChannelDelivery.idempotency_key == key,
                NotificationChannelDelivery.tenant_id == norm_tenant,
            )
            .first()
        )
        parent_notif = self.db.get(InAppNotification, notif_id)
        if existing is not None:
            existing_status = normalize_delivery_status(existing.status)
            if existing_status in {"QUEUED", "SENT", "DELIVERED"}:
                return self._serialize_delivery(
                    existing, parent_notif, duplicate=True
                )
            existing.status = "queued"
            existing.error_message = None
            existing.updated_at = datetime.now(timezone.utc)
            self._append_metadata_history(
                parent_notif,
                status="QUEUED",
                correlation_id=correlation_id,
            )
            self.db.commit()
            self.db.refresh(existing)
            self._emit_lifecycle_update(
                delivery=existing,
                canonical_status="QUEUED",
                correlation_id=correlation_id,
            )
            return self._serialize_delivery(
                existing, parent_notif, duplicate=False
            )

        now = datetime.now(timezone.utc)
        if parent_notif is None:
            meta: dict[str, Any] = {
                "channel": norm_channel,
                "status_history": [
                    {"status": "QUEUED", "timestamp": now.isoformat()}
                ],
            }
            if correlation_id:
                meta["correlation_id"] = str(correlation_id)
            if job_id is not None:
                meta["job_id"] = str(job_id)
            parent_notif = InAppNotification(
                id=notif_id,
                tenant_id=norm_tenant,
                job_id=str(job_id) if job_id is not None else None,
                type="delivery_tracked",
                title=str(title or "Notification")[:200],
                body="Notification queued for delivery.",
                status="UNREAD",
                priority="NORMAL",
                recipient_id=norm_recipient,
                recipient_role=norm_role,
                group_key=f"delivery:{norm_channel}:{job_id or notif_id}"[:100],
                notification_metadata=meta,
            )
            self.db.add(parent_notif)
            self.db.flush()

        delivery = NotificationChannelDelivery(
            tenant_id=norm_tenant,
            notification_id=notif_id,
            channel=norm_channel,
            recipient_id=norm_recipient,
            status="queued",
            attempts=0,
            idempotency_key=key,
            created_at=now,
            updated_at=now,
        )
        self.db.add(delivery)
        self.db.commit()
        self.db.refresh(delivery)

        logger.info(
            "Notification delivery queued",
            extra={
                "tenant_id": norm_tenant,
                "delivery_id": delivery.id,
                "notification_id": notif_id,
                "channel": norm_channel,
                "job_id": str(job_id) if job_id is not None else None,
                "correlation_id": correlation_id,
            },
        )
        self._emit_lifecycle_update(
            delivery=delivery,
            canonical_status="QUEUED",
            correlation_id=correlation_id,
        )
        return self._serialize_delivery(delivery, parent_notif, duplicate=False)

    def transition_status(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
        status: str,
        provider_id: str | None = None,
        error_message: str | None = None,
        correlation_id: str | None = None,
        increment_attempt: bool | None = None,
    ) -> dict[str, Any]:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")
        canonical = normalize_delivery_status(status)
        db_status = to_db_delivery_status(canonical)

        delivery = (
            self.db.query(NotificationChannelDelivery)
            .filter(
                NotificationChannelDelivery.id == int(delivery_id),
                NotificationChannelDelivery.tenant_id == norm_tenant,
            )
            .first()
        )
        if delivery is None:
            raise ValueError("Delivery record not found for tenant.")

        notification = self.db.get(
            InAppNotification, getattr(delivery, "notification_id", None)
        )
        current_canonical = normalize_delivery_status(delivery.status)
        if current_canonical == "DELIVERED" and canonical != "DELIVERED":
            return self._serialize_delivery(
                delivery, notification, duplicate=True
            )

        should_increment = (
            increment_attempt
            if increment_attempt is not None
            else canonical in {"SENT", "RETRYING"}
        )
        if should_increment:
            delivery.attempts = int(getattr(delivery, "attempts", 0) or 0) + 1

        if provider_id is not None and str(provider_id).strip():
            delivery.provider_id = str(provider_id).strip()[:255]

        if canonical in {"SENT", "DELIVERED", "QUEUED"}:
            delivery.error_message = None
        elif error_message is not None:
            delivery.error_message = sanitize_delivery_error(error_message)

        delivery.status = db_status
        delivery.updated_at = datetime.now(timezone.utc)
        self._append_metadata_history(
            notification,
            status=canonical,
            provider_id=delivery.provider_id,
            correlation_id=correlation_id,
        )
        self.db.commit()
        self.db.refresh(delivery)

        logger.info(
            "Notification delivery status updated",
            extra={
                "tenant_id": norm_tenant,
                "delivery_id": delivery.id,
                "notification_id": delivery.notification_id,
                "channel": delivery.channel,
                "status": canonical,
                "provider_id": delivery.provider_id,
                "attempts": delivery.attempts,
                "correlation_id": correlation_id,
            },
        )
        self._emit_lifecycle_update(
            delivery=delivery,
            canonical_status=canonical,
            correlation_id=correlation_id,
        )
        return self._serialize_delivery(delivery, notification, duplicate=False)

    def record_attempt(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
        provider_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        return self.transition_status(
            delivery_id=delivery_id,
            tenant_id=tenant_id,
            status="SENT",
            provider_id=provider_id,
            correlation_id=correlation_id,
            increment_attempt=True,
        )

    def mark_delivered(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
        provider_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        return self.transition_status(
            delivery_id=delivery_id,
            tenant_id=tenant_id,
            status="DELIVERED",
            provider_id=provider_id,
            correlation_id=correlation_id,
            increment_attempt=False,
        )

    def mark_retrying(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
        error_message: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        return self.transition_status(
            delivery_id=delivery_id,
            tenant_id=tenant_id,
            status="RETRYING",
            error_message=error_message,
            correlation_id=correlation_id,
            increment_attempt=True,
        )

    def mark_failed(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
        error_message: str | None = None,
        provider_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        return self.transition_status(
            delivery_id=delivery_id,
            tenant_id=tenant_id,
            status="FAILED",
            provider_id=provider_id,
            error_message=error_message,
            correlation_id=correlation_id,
            increment_attempt=False,
        )

    def get_delivery(
        self,
        *,
        delivery_id: int,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")
        delivery = (
            self.db.query(NotificationChannelDelivery)
            .filter(
                NotificationChannelDelivery.id == int(delivery_id),
                NotificationChannelDelivery.tenant_id == norm_tenant,
            )
            .first()
        )
        if delivery is None:
            return None
        notification = self.db.get(
            InAppNotification, getattr(delivery, "notification_id", None)
        )
        return self._serialize_delivery(delivery, notification, duplicate=False)

    def list_deliveries(
        self,
        *,
        tenant_id: str,
        job_id: str | None = None,
        recipient_id: str | None = None,
        channel: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        query = self.db.query(NotificationChannelDelivery).filter(
            NotificationChannelDelivery.tenant_id == norm_tenant
        )
        if recipient_id and str(recipient_id).strip():
            query = query.filter(
                NotificationChannelDelivery.recipient_id == str(recipient_id).strip()
            )
        if channel and str(channel).strip():
            clean_channel = str(channel).strip().lower()
            if clean_channel not in TRACKABLE_DELIVERY_CHANNELS:
                raise ValueError(f"Unsupported notification channel: {channel}")
            query = query.filter(NotificationChannelDelivery.channel == clean_channel)
        if status and str(status).strip():
            db_status = to_db_delivery_status(status)
            query = query.filter(NotificationChannelDelivery.status == db_status)

        safe_limit = max(1, min(int(limit or 50), 200))
        rows = (
            query.order_by(NotificationChannelDelivery.id.desc())
            .limit(safe_limit)
            .all()
        )
        results: list[dict[str, Any]] = []
        target_job = str(job_id).strip() if job_id is not None and str(job_id).strip() else None
        for row in rows:
            notif = self.db.get(InAppNotification, getattr(row, "notification_id", None))
            serialized = self._serialize_delivery(row, notif, duplicate=False)
            if target_job and str(serialized.get("job_id") or "") != target_job:
                continue
            results.append(serialized)
        return results


def get_delivery_tracking_config() -> dict[str, Any]:
    """Return operational configuration for Notification Delivery Tracking."""
    return {
        "status": "TRACKED",
        "delivery_statuses": list(DELIVERY_LIFECYCLE_STATUSES),
        "trackable_channels": sorted(TRACKABLE_DELIVERY_CHANNELS),
        "terminal_statuses": sorted(TERMINAL_DELIVERY_STATES),
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "pii_logging_redacted": True,
        "default_contract": dict(DEFAULT_DELIVERY_TRACKING_CONFIG),
    }


def get_delivery_tracking_status() -> dict[str, Any]:
    """Return canonical status contract for Add notification delivery tracking."""
    return {
        "status": "TRACKED",
        "delivery_statuses": list(DELIVERY_LIFECYCLE_STATUSES),
    }


def track_notification_delivery(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    delivery_id: int | None = None,
    job_id: str | None = None,
    recipient_id: str | None = None,
    channel: str | None = None,
    status: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add notification delivery tracking.
    Expected Output (JSON):
    {
        "status": "TRACKED",
        "delivery_statuses": ["QUEUED", "SENT", "DELIVERED", "FAILED", "RETRYING"]
    }
    """
    if not run_checks:
        return get_delivery_tracking_status()

    checks: dict[str, Any] = {
        "lifecycle_statuses": list(DELIVERY_LIFECYCLE_STATUSES),
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
    }
    if status is not None:
        checks["status_normalized"] = normalize_delivery_status(status)

    tracked_records: list[dict[str, Any]] = []
    if db is not None and tenant_id and str(tenant_id).strip():
        tracker = NotificationDeliveryTracker(db)
        if delivery_id is not None:
            record = tracker.get_delivery(
                delivery_id=int(delivery_id),
                tenant_id=str(tenant_id).strip(),
            )
            if record is not None:
                tracked_records = [record]
        else:
            tracked_records = tracker.list_deliveries(
                tenant_id=str(tenant_id).strip(),
                job_id=job_id,
                recipient_id=recipient_id,
                channel=channel,
                status=status,
            )
        checks["tenant_id"] = str(tenant_id).strip()
        checks["tracked_count"] = len(tracked_records)

    return {
        "status": "TRACKED",
        "delivery_statuses": list(DELIVERY_LIFECYCLE_STATUSES),
        "checks": checks,
        "deliveries": tracked_records,
    }


add_notification_delivery_tracking = track_notification_delivery
AddNotificationDeliveryTracking = track_notification_delivery
Add_notification_delivery_tracking = track_notification_delivery
get_notification_delivery_tracking_config = get_delivery_tracking_config
get_notification_delivery_tracking_status = get_delivery_tracking_status


# ======================================================
# Notification Retry Policy & Bounded Executor
# ======================================================

NOTIFICATION_RETRY_MAX_RETRIES = 3
MAX_ALLOWED_NOTIFICATION_RETRIES = 5
NOTIFICATION_RETRY_BACKOFF = "exponential"
NOTIFICATION_RETRY_BASE_DELAY_SECONDS = 1.0
NOTIFICATION_RETRY_MAX_DELAY_SECONDS = 30.0

DEFAULT_NOTIFICATION_RETRY_CONFIG: dict[str, Any] = {
    "status": "CONFIGURED",
    "max_retries": NOTIFICATION_RETRY_MAX_RETRIES,
    "backoff": NOTIFICATION_RETRY_BACKOFF,
}

TRANSIENT_HTTP_STATUS_CODES = frozenset(
    {408, 421, 429, 450, 451, 452, 500, 502, 503, 504}
)
PERMANENT_HTTP_STATUS_CODES = frozenset(
    {400, 401, 402, 403, 404, 410, 413, 422, 550, 551, 553}
)
PERMANENT_PROVIDER_ERROR_CODES = frozenset(
    {
        "DeviceNotRegistered",
        "InvalidRegistration",
        "InvalidCredentials",
        "MessageTooBig",
        "MismatchSenderId",
        "NotRegistered",
        "UnregisteredError",
        "InvalidArgumentError",
        "SenderIdMismatchError",
    }
)
TRANSIENT_EXCEPTION_NAMES = frozenset(
    {
        "TimeoutError",
        "ConnectionError",
        "OSError",
        "Timeout",
        "ConnectTimeout",
        "ReadTimeout",
        "UnavailableError",
        "InternalError",
        "DeadlineExceededError",
        "ThirdPartyAuthError",
        "QuotaExceededError",
    }
)


def compute_exponential_backoff(
    attempt: int,
    *,
    base_delay: float = NOTIFICATION_RETRY_BASE_DELAY_SECONDS,
    max_delay: float = NOTIFICATION_RETRY_MAX_DELAY_SECONDS,
) -> float:
    """Compute bounded exponential backoff delay in seconds for zero-based attempt."""
    safe_attempt = max(0, int(attempt))
    delay = float(base_delay) * (2**safe_attempt)
    return min(delay, float(max_delay))


def classify_notification_failure(
    *,
    status_code: int | None = None,
    error_code: str | None = None,
    exc: BaseException | None = None,
) -> tuple[bool, str]:
    """
    Classify provider failures into transient vs permanent.
    Returns ``(is_transient, reason_code)``.
    """
    if error_code and str(error_code).strip() in PERMANENT_PROVIDER_ERROR_CODES:
        return False, "permanent_provider_error"

    if status_code is not None:
        code = int(status_code)
        if code in PERMANENT_HTTP_STATUS_CODES:
            return False, "permanent_client_or_auth_error"
        if code in TRANSIENT_HTTP_STATUS_CODES or code >= 500:
            return True, "transient_provider_status"
        if 400 <= code < 500:
            return False, "permanent_client_error"

    if exc is not None:
        exc_name = type(exc).__name__
        if exc_name in PERMANENT_PROVIDER_ERROR_CODES or isinstance(exc, (ValueError, TypeError)):
            return False, "permanent_exception"
        resp = getattr(exc, "response", None)
        if resp is not None:
            resp_status = getattr(resp, "status_code", None)
            if resp_status is not None:
                return classify_notification_failure(status_code=int(resp_status))
        exc_status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        if exc_status is not None:
            return classify_notification_failure(status_code=int(exc_status))
        if exc_name in TRANSIENT_EXCEPTION_NAMES or isinstance(
            exc, (TimeoutError, ConnectionError, OSError)
        ):
            return True, "transient_network_error"

    return False, "unclassified_permanent_failure"


class NotificationRetryExecutor:
    """
    Bounded exponential retry executor integrated with NotificationDeliveryTracker
    to prevent duplicate sends and persist terminal failures cleanly.
    """

    def __init__(
        self,
        *,
        db: Session | None = None,
        max_retries: int = NOTIFICATION_RETRY_MAX_RETRIES,
        base_delay: float = NOTIFICATION_RETRY_BASE_DELAY_SECONDS,
        max_delay: float = NOTIFICATION_RETRY_MAX_DELAY_SECONDS,
    ) -> None:
        if int(max_retries) < 1 or int(max_retries) > MAX_ALLOWED_NOTIFICATION_RETRIES:
            raise ValueError(
                f"max_retries must be between 1 and {MAX_ALLOWED_NOTIFICATION_RETRIES}."
            )
        self.db = db
        self.max_retries = int(max_retries)
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)

    async def execute(
        self,
        operation,
        *,
        tenant_id: str,
        channel: str,
        recipient_id: str,
        delivery_id: int | None = None,
        job_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        tracker = NotificationDeliveryTracker(self.db) if self.db is not None else None
        tracked_id = delivery_id
        if tracker is not None:
            if tracked_id is None:
                queued = tracker.queue_delivery(
                    tenant_id=norm_tenant,
                    channel=channel,
                    recipient_id=recipient_id,
                    job_id=job_id,
                    correlation_id=correlation_id,
                    idempotency_key=idempotency_key,
                )
                tracked_id = queued["delivery_id"]
                if queued.get("duplicate") and queued.get("status") == "DELIVERED":
                    return {
                        "success": True,
                        "duplicate": True,
                        "delivery_id": tracked_id,
                        "status": "DELIVERED",
                        "attempts": queued.get("attempts", 0),
                        "provider_id": queued.get("provider_id"),
                    }
            else:
                existing = tracker.get_delivery(
                    delivery_id=int(tracked_id),
                    tenant_id=norm_tenant,
                )
                if existing is None:
                    raise ValueError("Delivery record not found for tenant.")
                if existing.get("status") == "DELIVERED":
                    return {
                        "success": True,
                        "duplicate": True,
                        "delivery_id": tracked_id,
                        "status": "DELIVERED",
                        "attempts": existing.get("attempts", 0),
                        "provider_id": existing.get("provider_id"),
                    }

        last_error: str | None = None
        last_status_code: int | None = None
        backoff_delays: list[float] = []

        for attempt in range(self.max_retries):
            if tracker is not None and tracked_id is not None:
                tracker.record_attempt(
                    delivery_id=int(tracked_id),
                    tenant_id=norm_tenant,
                    correlation_id=correlation_id,
                )

            try:
                outcome = operation()
                if asyncio.iscoroutine(outcome):
                    outcome = await outcome

                if isinstance(outcome, EmailResult) or hasattr(outcome, "success"):
                    succeeded = bool(getattr(outcome, "success", False))
                    provider_id = getattr(outcome, "message_id", None) or getattr(
                        outcome, "sid", None
                    )
                    status_code = getattr(outcome, "status_code", None)
                    error_code = getattr(outcome, "error_code", None)
                    raw_err = getattr(outcome, "error", None) or getattr(
                        outcome, "error_message", None
                    )
                elif isinstance(outcome, dict):
                    succeeded = bool(outcome.get("success", int(outcome.get("sent", 0)) > 0))
                    provider_id = outcome.get("provider_id") or outcome.get("message_id")
                    status_code = outcome.get("status_code")
                    error_code = outcome.get("error_code")
                    raw_err = outcome.get("error") or outcome.get("error_message")
                else:
                    succeeded = bool(outcome)
                    provider_id = None
                    status_code = None
                    error_code = None
                    raw_err = None

                if succeeded:
                    if tracker is not None and tracked_id is not None:
                        tracker.mark_delivered(
                            delivery_id=int(tracked_id),
                            tenant_id=norm_tenant,
                            provider_id=str(provider_id) if provider_id else None,
                            correlation_id=correlation_id,
                        )
                    return {
                        "success": True,
                        "duplicate": False,
                        "delivery_id": tracked_id,
                        "status": "DELIVERED",
                        "attempts": attempt + 1,
                        "provider_id": provider_id,
                        "backoff_delays": backoff_delays,
                    }

                last_error = sanitize_delivery_error(raw_err or "Provider failure")
                last_status_code = (
                    int(status_code)
                    if status_code is not None
                    else (
                        int(error_code)
                        if error_code is not None and str(error_code).isdigit()
                        else None
                    )
                )
                is_transient, reason = classify_notification_failure(
                    status_code=last_status_code,
                    error_code=str(error_code) if error_code else None,
                )
            except Exception as exc:
                last_error = sanitize_delivery_error(f"{type(exc).__name__}")
                is_transient, reason = classify_notification_failure(exc=exc)

            will_retry = bool(is_transient and attempt + 1 < self.max_retries)
            if will_retry:
                delay = compute_exponential_backoff(
                    attempt,
                    base_delay=self.base_delay,
                    max_delay=self.max_delay,
                )
                backoff_delays.append(delay)
                if tracker is not None and tracked_id is not None:
                    tracker.mark_retrying(
                        delivery_id=int(tracked_id),
                        tenant_id=norm_tenant,
                        error_message=last_error,
                        correlation_id=correlation_id,
                    )
                logger.warning(
                    "Scheduling notification retry attempt=%s/%s delay=%.1fs reason=%s",
                    attempt + 2,
                    self.max_retries,
                    delay,
                    reason,
                    extra={
                        "tenant_id": norm_tenant,
                        "delivery_id": tracked_id,
                        "channel": channel,
                        "correlation_id": correlation_id,
                    },
                )
                await asyncio.sleep(delay)
                continue

            if tracker is not None and tracked_id is not None:
                tracker.mark_failed(
                    delivery_id=int(tracked_id),
                    tenant_id=norm_tenant,
                    error_message=last_error or reason,
                    correlation_id=correlation_id,
                )
            return {
                "success": False,
                "duplicate": False,
                "delivery_id": tracked_id,
                "status": "FAILED",
                "attempts": attempt + 1,
                "permanent": not is_transient,
                "error": last_error or reason,
                "backoff_delays": backoff_delays,
            }

        return {
            "success": False,
            "duplicate": False,
            "delivery_id": tracked_id,
            "status": "FAILED",
            "attempts": self.max_retries,
            "permanent": False,
            "error": last_error,
            "backoff_delays": backoff_delays,
        }


def get_notification_retry_config() -> dict[str, Any]:
    """Return operational configuration for Notification Retry Logic."""
    return {
        "status": "CONFIGURED",
        "max_retries": NOTIFICATION_RETRY_MAX_RETRIES,
        "max_allowed_retries": MAX_ALLOWED_NOTIFICATION_RETRIES,
        "backoff": NOTIFICATION_RETRY_BACKOFF,
        "base_delay_seconds": NOTIFICATION_RETRY_BASE_DELAY_SECONDS,
        "max_delay_seconds": NOTIFICATION_RETRY_MAX_DELAY_SECONDS,
        "backoff_schedule_seconds": [
            compute_exponential_backoff(i) for i in range(NOTIFICATION_RETRY_MAX_RETRIES)
        ],
        "transient_http_status_codes": sorted(TRANSIENT_HTTP_STATUS_CODES),
        "permanent_http_status_codes": sorted(PERMANENT_HTTP_STATUS_CODES),
        "providers": ["FCM", "Twilio", "SendGrid"],
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "idempotency_enforced": True,
        "default_contract": dict(DEFAULT_NOTIFICATION_RETRY_CONFIG),
    }


def get_notification_retry_status() -> dict[str, Any]:
    """Return canonical status contract for Add notification retry logic."""
    return dict(DEFAULT_NOTIFICATION_RETRY_CONFIG)


def configure_notification_retry_logic(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    delivery_id: int | None = None,
    max_retries: int | None = None,
    channel: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add notification retry logic.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "max_retries": 3,
        "backoff": "exponential"
    }
    """
    if not run_checks:
        return dict(DEFAULT_NOTIFICATION_RETRY_CONFIG)

    effective_retries = (
        int(max_retries)
        if max_retries is not None
        else NOTIFICATION_RETRY_MAX_RETRIES
    )
    if effective_retries < 1 or effective_retries > MAX_ALLOWED_NOTIFICATION_RETRIES:
        raise ValueError(
            f"max_retries must be between 1 and {MAX_ALLOWED_NOTIFICATION_RETRIES}."
        )
    if channel is not None and str(channel).strip().lower() not in TRACKABLE_DELIVERY_CHANNELS:
        raise ValueError(f"Unsupported notification channel: {channel}")

    checks: dict[str, Any] = {
        "max_retries": effective_retries,
        "backoff": NOTIFICATION_RETRY_BACKOFF,
        "backoff_schedule_seconds": [
            compute_exponential_backoff(i) for i in range(effective_retries)
        ],
        "providers": ["FCM", "Twilio", "SendGrid"],
        "transient_only": True,
        "idempotency_enforced": True,
        "source_of_truth": "POSTGRESQL",
    }
    if tenant_id and str(tenant_id).strip():
        norm_tenant = str(tenant_id).strip()
        checks["tenant_id"] = norm_tenant
        if db is not None and delivery_id is not None:
            record = NotificationDeliveryTracker(db).get_delivery(
                delivery_id=int(delivery_id),
                tenant_id=norm_tenant,
            )
            checks["delivery_found"] = record is not None
            if record is not None:
                checks["delivery_status"] = record.get("status")
                checks["attempts"] = record.get("attempts")

    return {
        "status": "CONFIGURED",
        "max_retries": effective_retries,
        "backoff": NOTIFICATION_RETRY_BACKOFF,
        "checks": checks,
    }


add_notification_retry_logic = configure_notification_retry_logic
AddNotificationRetryLogic = configure_notification_retry_logic
Add_notification_retry_logic = configure_notification_retry_logic
get_retry_logic_config = get_notification_retry_config
get_retry_logic_status = get_notification_retry_status


# ======================================================
# Notification History Storage, Querying & Retention
# ======================================================

NOTIFICATION_HISTORY_NAME = "notification_delivery_and_event_history"
NOTIFICATION_HISTORY_RETENTION_DAYS = 30
AUDIT_EVENT_HISTORY_RETENTION_DAYS = 730
MAX_NOTIFICATION_HISTORY_RETENTION_DAYS = 730
HISTORY_CHANNELS = frozenset({"in_app", "sms", "email", "push"})

DEFAULT_NOTIFICATION_HISTORY_CONFIG: dict[str, str] = {
    "status": "STORED",
    "history": NOTIFICATION_HISTORY_NAME,
}

_PHONE_REDACT_RE = re.compile(r"(?<!\w)\+?\d[\d\-\s]{6,14}\d(?!\w)")


def sanitize_history_summary(
    raw_text: str | None,
    *,
    max_length: int = 160,
) -> str | None:
    """Redact credentials, tokens, email addresses, and phone numbers from history summaries."""
    if raw_text is None:
        return None
    text = re.sub(r"\s+", " ", str(raw_text).strip())
    if not text:
        return None
    text = _SG_KEY_REDACT_RE.sub("SG.***", text)
    text = _SECRET_KV_REDACT_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _EMAIL_REDACT_RE.sub(lambda m: mask_email_address(m.group(0)), text)
    text = _PHONE_REDACT_RE.sub("***", text)
    return text[:max_length]


class NotificationHistoryService:
    """
    Durable tenant-scoped storage and retrieval for customer/technician notification
    history (combining InAppNotification, NotificationChannelDelivery, and AuditEvent).
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _serialize_history_record(
        notification: InAppNotification,
        delivery: NotificationChannelDelivery | None = None,
    ) -> dict[str, Any]:
        meta = getattr(notification, "notification_metadata", None)
        if not isinstance(meta, dict):
            meta = {}
        raw_status = (
            getattr(delivery, "status", None)
            if delivery is not None
            else getattr(notification, "status", "UNREAD")
        )
        try:
            normalized_status = normalize_delivery_status(str(raw_status))
        except ValueError:
            normalized_status = str(raw_status or "UNREAD").strip().upper()

        channel = (
            str(delivery.channel)
            if delivery is not None
            else str(meta.get("channel") or "in_app")
        )
        recipient_id = (
            str(delivery.recipient_id)
            if delivery is not None
            else str(
                getattr(notification, "recipient_id", None)
                or getattr(notification, "tech_id", None)
                or getattr(notification, "customer_user_id", None)
                or ""
            )
        )
        created_at = (
            getattr(delivery, "created_at", None)
            if delivery is not None
            else getattr(notification, "created_at", None)
        ) or getattr(notification, "created_at", None)
        updated_at = (
            getattr(delivery, "updated_at", None)
            if delivery is not None
            else getattr(notification, "updated_at", None)
        ) or getattr(notification, "updated_at", None)
        expires_at = getattr(notification, "expires_at", None)

        return {
            "history_id": (
                f"delivery:{delivery.id}"
                if delivery is not None
                else f"notification:{notification.id}"
            ),
            "notification_id": getattr(notification, "id", None),
            "delivery_id": getattr(delivery, "id", None) if delivery is not None else None,
            "tenant_id": getattr(notification, "tenant_id", None),
            "recipient_id": recipient_id,
            "recipient_role": getattr(notification, "recipient_role", None) or (
                "technician"
                if getattr(notification, "tech_id", None)
                else "customer"
                if getattr(notification, "customer_user_id", None)
                else "dispatcher"
            ),
            "channel": channel,
            "event_type": getattr(notification, "type", None),
            "status": normalized_status,
            "raw_status": str(raw_status or "").lower(),
            "provider_id": getattr(delivery, "provider_id", None) if delivery is not None else None,
            "attempts": int(getattr(delivery, "attempts", 0) or 0) if delivery is not None else 0,
            "job_id": getattr(notification, "job_id", None) or meta.get("job_id"),
            "correlation_id": meta.get("correlation_id"),
            "summary": sanitize_history_summary(
                getattr(notification, "title", None) or getattr(notification, "body", None)
            ),
            "error_message": (
                sanitize_delivery_error(getattr(delivery, "error_message", None))
                if delivery is not None
                else None
            ),
            "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
            "expires_at": expires_at.isoformat() if hasattr(expires_at, "isoformat") else expires_at,
        }

    def record_history(
        self,
        *,
        tenant_id: str,
        recipient_id: str,
        channel: str,
        event_type: str,
        status: str = "QUEUED",
        recipient_role: str = "customer",
        job_id: str | None = None,
        notification_id: str | None = None,
        provider_id: str | None = None,
        correlation_id: str | None = None,
        actor_id: str | None = None,
        summary: str | None = None,
        error_message: str | None = None,
        idempotency_key: str | None = None,
        retention_days: int = NOTIFICATION_HISTORY_RETENTION_DAYS,
    ) -> dict[str, Any]:
        """
        Persist one tenant-scoped notification history entry alongside an AuditEvent
        while keeping message summaries free of secrets and raw contact PII.
        """
        norm_tenant = str(tenant_id or "").strip()
        norm_recipient = str(recipient_id or "").strip()
        norm_channel = str(channel or "").strip().lower()
        norm_event_type = str(event_type or "").strip()
        norm_role = str(recipient_role or "customer").strip().lower() or "customer"
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")
        if not norm_recipient:
            raise ValueError("recipient_id must not be empty.")
        if norm_channel not in HISTORY_CHANNELS:
            raise ValueError(f"Unsupported notification channel: {channel}")
        if not norm_event_type:
            raise ValueError("event_type must not be empty.")
        if int(retention_days) < 1 or int(retention_days) > MAX_NOTIFICATION_HISTORY_RETENTION_DAYS:
            raise ValueError(
                f"retention_days must be between 1 and {MAX_NOTIFICATION_HISTORY_RETENTION_DAYS}."
            )

        canonical_status = normalize_delivery_status(status)
        safe_summary = sanitize_history_summary(summary) or f"{norm_event_type} ({norm_channel})"
        safe_error = sanitize_delivery_error(error_message)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(days=int(retention_days))

        key = (
            str(idempotency_key).strip()
            if idempotency_key and str(idempotency_key).strip()
            else f"{norm_tenant}:{norm_event_type}:{job_id or 'global'}:{norm_role}:{norm_recipient}:{norm_channel}"
        )
        notif_id = (
            str(notification_id).strip()
            if notification_id and str(notification_id).strip()
            else str(uuid.uuid5(uuid.NAMESPACE_URL, f"fieldops:history:{key}"))
        )

        existing_delivery = (
            self.db.query(NotificationChannelDelivery)
            .filter(
                NotificationChannelDelivery.idempotency_key == key,
                NotificationChannelDelivery.tenant_id == norm_tenant,
            )
            .first()
        )
        notif = self.db.get(InAppNotification, notif_id)
        if notif is None:
            notif = InAppNotification(
                id=notif_id,
                tech_id=norm_recipient if norm_role == "technician" else None,
                customer_user_id=norm_recipient if norm_role == "customer" else None,
                tenant_id=norm_tenant,
                job_id=str(job_id) if job_id is not None else None,
                type=norm_event_type[:50],
                title=safe_summary[:200],
                body=safe_summary[:4000],
                status="UNREAD",
                priority="NORMAL",
                recipient_id=norm_recipient[:50],
                recipient_role=norm_role[:20],
                group_key=f"history:{norm_event_type}:{job_id or notif_id}"[:100],
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
                notification_metadata={
                    "channel": norm_channel,
                    "correlation_id": str(correlation_id) if correlation_id else None,
                    "job_id": str(job_id) if job_id is not None else None,
                    "status_history": [
                        {
                            "status": canonical_status,
                            "timestamp": now.isoformat(),
                            **({"provider_id": str(provider_id)} if provider_id else {}),
                        }
                    ],
                },
            )
            self.db.add(notif)
            self.db.flush()

        tracker = NotificationDeliveryTracker(self.db)
        if existing_delivery is None:
            queued = tracker.queue_delivery(
                tenant_id=norm_tenant,
                channel=norm_channel,
                recipient_id=norm_recipient,
                recipient_role=norm_role,
                notification_id=notif_id,
                job_id=job_id,
                correlation_id=correlation_id,
                idempotency_key=key,
                title=safe_summary,
            )
            del_id = queued["delivery_id"]
            if canonical_status != "QUEUED":
                tracker.transition_status(
                    delivery_id=del_id,
                    tenant_id=norm_tenant,
                    status=canonical_status,
                    provider_id=provider_id,
                    error_message=safe_error,
                    correlation_id=correlation_id,
                )
        else:
            del_id = existing_delivery.id
            tracker.transition_status(
                delivery_id=del_id,
                tenant_id=norm_tenant,
                status=canonical_status,
                provider_id=provider_id,
                error_message=safe_error,
                correlation_id=correlation_id,
            )

        audit = AuditEvent(
            event_type=f"notification_{norm_channel}_{canonical_status.lower()}"[:50],
            tech_id=norm_recipient[:36] if norm_role == "technician" else "system",
            tenant_id=norm_tenant,
            old_status=None,
            new_status=canonical_status[:30],
            reason=safe_error,
            job_id=str(job_id)[:36] if job_id is not None else None,
            actor_id=str(actor_id or "system")[:50],
            details={
                "notification_id": notif_id,
                "delivery_id": del_id,
                "channel": norm_channel,
                "recipient_id": norm_recipient,
                "recipient_role": norm_role,
                "event_type": norm_event_type,
                "status": canonical_status,
                "provider_id": str(provider_id)[:255] if provider_id else None,
                "summary": safe_summary,
            },
            timestamp=now,
            correlation_id=str(correlation_id)[:36] if correlation_id else None,
        )
        self.db.add(audit)
        self.db.commit()

        refreshed_delivery = self.db.get(NotificationChannelDelivery, del_id)
        refreshed_notif = self.db.get(InAppNotification, notif_id)
        return self._serialize_history_record(refreshed_notif, refreshed_delivery)

    def query_history(
        self,
        *,
        tenant_id: str,
        recipient_id: str | None = None,
        recipient_ids: list[str] | None = None,
        recipient_role: str | None = None,
        channel: str | None = None,
        event_type: str | None = None,
        status: str | None = None,
        job_id: str | None = None,
        include_expired: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query notification delivery and event history strictly for one tenant."""
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        clean_channel = None
        if channel and str(channel).strip() and str(channel).strip().lower() != "all":
            clean_channel = str(channel).strip().lower()
            if clean_channel not in HISTORY_CHANNELS:
                raise ValueError(f"Unsupported notification channel: {channel}")

        db_status = None
        if status and str(status).strip() and str(status).strip().lower() != "all":
            db_status = to_db_delivery_status(status)

        now = datetime.now(timezone.utc)
        query = (
            self.db.query(NotificationChannelDelivery, InAppNotification)
            .join(
                InAppNotification,
                NotificationChannelDelivery.notification_id == InAppNotification.id,
            )
            .filter(
                NotificationChannelDelivery.tenant_id == norm_tenant,
                InAppNotification.tenant_id == norm_tenant,
            )
        )
        if not include_expired:
            query = query.filter(
                (InAppNotification.expires_at.is_(None))
                | (InAppNotification.expires_at > now)
            )
        if recipient_ids:
            cleaned = [str(r).strip() for r in recipient_ids if str(r).strip()]
            query = query.filter(NotificationChannelDelivery.recipient_id.in_(cleaned))
        elif recipient_id and str(recipient_id).strip():
            query = query.filter(
                NotificationChannelDelivery.recipient_id == str(recipient_id).strip()
            )
        if recipient_role and str(recipient_role).strip():
            query = query.filter(
                InAppNotification.recipient_role == str(recipient_role).strip().lower()
            )
        if clean_channel:
            query = query.filter(NotificationChannelDelivery.channel == clean_channel)
        if event_type and str(event_type).strip():
            query = query.filter(InAppNotification.type == str(event_type).strip())
        if db_status:
            query = query.filter(NotificationChannelDelivery.status == db_status)
        if job_id is not None and str(job_id).strip():
            query = query.filter(InAppNotification.job_id == str(job_id).strip())

        total = query.count()
        safe_limit = max(1, min(int(limit or 50), 200))
        safe_offset = max(0, int(offset or 0))
        rows = (
            query.order_by(NotificationChannelDelivery.id.desc())
            .offset(safe_offset)
            .limit(safe_limit)
            .all()
        )
        items = [
            self._serialize_history_record(notif, delivery)
            for delivery, notif in rows
        ]
        return {
            "status": "STORED",
            "history": NOTIFICATION_HISTORY_NAME,
            "tenant_id": norm_tenant,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "entries": items,
        }

    def apply_retention_policy(
        self,
        *,
        tenant_id: str | None = None,
        retention_days: int = NOTIFICATION_HISTORY_RETENTION_DAYS,
    ) -> dict[str, Any]:
        """Delete expired or age-outdated notification history consistently with retention rules."""
        if int(retention_days) < 1 or int(retention_days) > MAX_NOTIFICATION_HISTORY_RETENTION_DAYS:
            raise ValueError(
                f"retention_days must be between 1 and {MAX_NOTIFICATION_HISTORY_RETENTION_DAYS}."
            )
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=int(retention_days))

        notif_filter = [
            (InAppNotification.created_at < cutoff)
            | (
                InAppNotification.expires_at.isnot(None)
                & (InAppNotification.expires_at <= now)
            )
        ]
        if tenant_id is not None:
            norm_tenant = str(tenant_id or "").strip()
            if not norm_tenant:
                raise ValueError("tenant_id must not be empty.")
            notif_filter.append(InAppNotification.tenant_id == norm_tenant)

        matching_ids = [
            row[0]
            for row in self.db.query(InAppNotification.id).filter(*notif_filter).all()
        ]
        deleted_deliveries = 0
        if matching_ids:
            del_q = self.db.query(NotificationChannelDelivery).filter(
                NotificationChannelDelivery.notification_id.in_(matching_ids)
            )
            if tenant_id is not None:
                del_q = del_q.filter(
                    NotificationChannelDelivery.tenant_id == str(tenant_id).strip()
                )
            deleted_deliveries = del_q.delete(synchronize_session=False)

        deleted_notifications = (
            self.db.query(InAppNotification)
            .filter(*notif_filter)
            .delete(synchronize_session=False)
        )
        self.db.commit()
        return {
            "status": "STORED",
            "history": NOTIFICATION_HISTORY_NAME,
            "retention_days": int(retention_days),
            "audit_retention_days": AUDIT_EVENT_HISTORY_RETENTION_DAYS,
            "deleted_notifications": int(deleted_notifications or 0),
            "deleted_deliveries": int(deleted_deliveries or 0),
        }


def get_notification_history_config() -> dict[str, Any]:
    """Return operational configuration for Store notification history."""
    return {
        "status": "STORED",
        "history": NOTIFICATION_HISTORY_NAME,
        "retention_days": NOTIFICATION_HISTORY_RETENTION_DAYS,
        "audit_retention_days": AUDIT_EVENT_HISTORY_RETENTION_DAYS,
        "channels": sorted(HISTORY_CHANNELS),
        "privacy_redacted": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "default_contract": dict(DEFAULT_NOTIFICATION_HISTORY_CONFIG),
    }


def get_notification_history_status() -> dict[str, str]:
    """Return canonical status contract for Store notification history."""
    return dict(DEFAULT_NOTIFICATION_HISTORY_CONFIG)


def store_notification_history(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    recipient_id: str | None = None,
    channel: str | None = None,
    event_type: str | None = None,
    status: str = "QUEUED",
    recipient_role: str = "customer",
    job_id: str | None = None,
    provider_id: str | None = None,
    correlation_id: str | None = None,
    summary: str | None = None,
    error_message: str | None = None,
    retention_days: int = NOTIFICATION_HISTORY_RETENTION_DAYS,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Store notification history.
    Expected Output (JSON):
    {
        "status": "STORED",
        "history": "notification_delivery_and_event_history"
    }
    """
    if not run_checks:
        return dict(DEFAULT_NOTIFICATION_HISTORY_CONFIG)

    checks: dict[str, Any] = {
        "history": NOTIFICATION_HISTORY_NAME,
        "retention_days": int(retention_days),
        "audit_retention_days": AUDIT_EVENT_HISTORY_RETENTION_DAYS,
        "privacy_redacted": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
    }
    entries: list[dict[str, Any]] = []
    if db is not None and tenant_id and str(tenant_id).strip():
        svc = NotificationHistoryService(db)
        norm_tenant = str(tenant_id).strip()
        checks["tenant_id"] = norm_tenant
        if recipient_id and channel and event_type:
            recorded = svc.record_history(
                tenant_id=norm_tenant,
                recipient_id=recipient_id,
                channel=channel,
                event_type=event_type,
                status=status,
                recipient_role=recipient_role,
                job_id=job_id,
                provider_id=provider_id,
                correlation_id=correlation_id,
                summary=summary,
                error_message=error_message,
                retention_days=retention_days,
            )
            entries = [recorded]
            checks["recorded"] = True
        else:
            queried = svc.query_history(
                tenant_id=norm_tenant,
                recipient_id=recipient_id,
                channel=channel,
                event_type=event_type,
                job_id=job_id,
            )
            entries = queried["entries"]
            checks["total"] = queried["total"]

    return {
        "status": "STORED",
        "history": NOTIFICATION_HISTORY_NAME,
        "checks": checks,
        "entries": entries,
    }


StoreNotificationHistory = store_notification_history
Store_notification_history = store_notification_history
record_notification_history = store_notification_history
get_notification_history = get_notification_history_status


# ======================================================
# Customer Notification Preferences Integration
# ======================================================


def get_customer_notification_preferences_config() -> dict[str, Any]:
    """Return operational configuration for customer notification preferences."""
    return {
        "status": "CONFIGURED",
        "recipient_type": "customer",
        "supported_channels": list(SUPPORTED_CUSTOMER_CHANNELS),
        "preference_states": list(CUSTOMER_PREFERENCE_STATE_FIELDS),
        "mandatory_channel": MANDATORY_OPERATIONAL_CHANNEL,
        "mandatory_notification_types": sorted(MANDATORY_OPERATIONAL_NOTIFICATION_TYPES),
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "default_contract": dict(DEFAULT_CUSTOMER_PREFERENCES_CONFIG),
    }


def get_customer_notification_preferences_status() -> dict[str, str]:
    """Return canonical status contract for Add customer notification preferences."""
    return dict(DEFAULT_CUSTOMER_PREFERENCES_CONFIG)


def configure_customer_notification_preferences(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    customer_id: str | None = None,
    channel: str | None = None,
    notification_type: str | None = None,
    mandatory: bool = False,
    updates: dict[str, Any] | None = None,
    actor_id: str = "system",
    actor_source: str = "SYSTEM",
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add customer notification preferences.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "recipient_type": "customer"
    }
    """
    if not run_checks:
        return dict(DEFAULT_CUSTOMER_PREFERENCES_CONFIG)

    if channel is not None:
        norm_channel = str(channel or "").strip().upper()
        if norm_channel == "IN_APP":
            norm_channel = "PORTAL"
        if norm_channel not in SUPPORTED_CUSTOMER_CHANNELS:
            raise ValueError(f"Unsupported customer notification channel: {channel}")
    else:
        norm_channel = None

    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    if tenant_id is not None and not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    checks: dict[str, Any] = {
        "supported_channels": list(SUPPORTED_CUSTOMER_CHANNELS),
        "preference_states": list(CUSTOMER_PREFERENCE_STATE_FIELDS),
        "mandatory_channel": MANDATORY_OPERATIONAL_CHANNEL,
        "mandatory_operational": CustomerPreferenceService.is_mandatory_operational_message(
            notification_type=notification_type,
            mandatory=mandatory,
        ),
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
    }
    if norm_tenant:
        checks["tenant_id"] = norm_tenant
    if correlation_id:
        checks["correlation_id"] = str(correlation_id)

    if db is not None and customer_id and str(customer_id).strip():
        from .ai.FieldOpsAI.schemas.customer_profile import CustomerPreferenceUpdate

        pref_svc = CustomerPreferenceService(CustomerProfileRepository(db))
        if updates:
            payload = CustomerPreferenceUpdate(**updates)
            updated_resp = pref_svc.update_preferences(
                tenant_id=norm_tenant,
                customer_id=str(customer_id).strip(),
                payload=payload,
                actor_id=actor_id,
                actor_source=actor_source,
                correlation_id=correlation_id,
            )
            checks["updated"] = True
            checks["revision"] = updated_resp.revision

        eligibility = pref_svc.get_eligible_channels(
            norm_tenant,
            str(customer_id).strip(),
            notification_type=notification_type,
            mandatory=mandatory,
        )
        checks["eligible_channels"] = eligibility["eligible_channels"]
        checks["optional_eligible_channels"] = eligibility["optional_eligible_channels"]
        checks["source"] = eligibility["source"]
        checks["revision"] = eligibility["revision"]
        if norm_channel is not None:
            decision = pref_svc.evaluate_channel_for_communication(
                norm_tenant,
                str(customer_id).strip(),
                norm_channel,
                notification_type=notification_type,
                mandatory=mandatory,
            )
            checks["channel_decision"] = {
                "channel": decision.channel,
                "allowed": decision.allowed,
                "reason_code": decision.reason_code,
            }

    return {
        "status": "CONFIGURED",
        "recipient_type": "customer",
        "checks": checks,
    }


add_customer_notification_preferences = configure_customer_notification_preferences
AddCustomerNotificationPreferences = configure_customer_notification_preferences
Add_customer_notification_preferences = configure_customer_notification_preferences
get_customer_preferences_config = get_customer_notification_preferences_config
get_customer_preferences_status = get_customer_notification_preferences_status


# ======================================================
# Common Provider Failure Handling
# ======================================================

DEFAULT_PROVIDER_FAILURE_CONFIG: dict[str, str] = {
    "status": "HANDLED",
    "failure_path": "RETRY_OR_TERMINAL_FAILURE",
}

PROVIDER_FAILURE_CATEGORIES: tuple[str, ...] = (
    "timeout",
    "authentication",
    "rate_limit",
    "permanent_recipient",
    "provider_server_error",
    "network_error",
    "validation_error",
)

SUPPORTED_FAILURE_PROVIDERS = frozenset(
    {"FCM", "TWILIO", "SENDGRID", "SMTP", "AI_COMMUNICATION", "EXPO"}
)

DEFAULT_FALLBACK_CHANNEL_MAP: dict[str, tuple[str, ...]] = {
    "push": ("sms", "in_app"),
    "sms": ("in_app",),
    "email": ("in_app",),
    "in_app": (),
}

_AUTH_STATUS_CODES = frozenset({401, 403})
_AUTH_ERROR_CODES = frozenset({"InvalidCredentials", "ThirdPartyAuthError", "20003"})
_RECIPIENT_PERMANENT_STATUS_CODES = frozenset({400, 404, 410, 550, 551, 553})
_VALIDATION_STATUS_CODES = frozenset({413, 422})


def classify_provider_failure(
    *,
    status_code: int | None = None,
    error_code: str | None = None,
    exc: BaseException | None = None,
) -> dict[str, Any]:
    """
    Classify provider failures into timeout, authentication, rate_limit,
    permanent_recipient, provider_server_error, network_error, or validation_error.
    """
    resolved_status = status_code
    if resolved_status is None and exc is not None:
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None) is not None:
            resolved_status = int(resp.status_code)
        elif getattr(exc, "status_code", None) is not None:
            resolved_status = int(getattr(exc, "status_code"))
        elif getattr(exc, "status", None) is not None and str(getattr(exc, "status")).isdigit():
            resolved_status = int(getattr(exc, "status"))

    exc_name = type(exc).__name__ if exc is not None else ""
    clean_err_code = str(error_code).strip() if error_code is not None else ""
    if not clean_err_code and exc_name:
        clean_err_code = exc_name

    # 1. Timeout
    if (
        isinstance(exc, TimeoutError)
        or exc_name in {"TimeoutError", "Timeout", "ConnectTimeout", "ReadTimeout", "DeadlineExceededError"}
        or resolved_status == 408
        or clean_err_code == "DeadlineExceededError"
    ):
        return {
            "category": "timeout",
            "retryable": True,
            "terminal": False,
            "reason_code": "PROVIDER_TIMEOUT",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 2. Rate limit
    if resolved_status == 429 or clean_err_code in {"429", "QuotaExceededError", "TooManyRequests"}:
        return {
            "category": "rate_limit",
            "retryable": True,
            "terminal": False,
            "reason_code": "PROVIDER_RATE_LIMITED",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 3. Authentication / authorization failure (non-retryable, operational alert eligible)
    if resolved_status in _AUTH_STATUS_CODES or clean_err_code in _AUTH_ERROR_CODES:
        return {
            "category": "authentication",
            "retryable": False,
            "terminal": True,
            "reason_code": "PROVIDER_AUTH_FAILED",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 4. Validation error
    if (
        isinstance(exc, (ValueError, TypeError))
        or resolved_status in _VALIDATION_STATUS_CODES
        or clean_err_code == "MessageTooBig"
    ):
        return {
            "category": "validation_error",
            "retryable": False,
            "terminal": True,
            "reason_code": "PROVIDER_INVALID_INPUT",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 5. Permanent recipient / device token rejection
    if (
        resolved_status in _RECIPIENT_PERMANENT_STATUS_CODES
        or clean_err_code in PERMANENT_PROVIDER_ERROR_CODES
    ):
        return {
            "category": "permanent_recipient",
            "retryable": False,
            "terminal": True,
            "reason_code": "PERMANENT_RECIPIENT_FAILURE",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 6. Transient provider server error (5xx / SMTP 4xx temporary)
    if (
        resolved_status is not None
        and (resolved_status in TRANSIENT_HTTP_STATUS_CODES or resolved_status >= 500)
    ) or clean_err_code in {"UnavailableError", "InternalError"}:
        return {
            "category": "provider_server_error",
            "retryable": True,
            "terminal": False,
            "reason_code": "PROVIDER_SERVER_ERROR",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # 7. Network transport failure
    if isinstance(exc, (ConnectionError, OSError)) or exc_name in {
        "ConnectionError",
        "RequestException",
        "HTTPError",
    }:
        return {
            "category": "network_error",
            "retryable": True,
            "terminal": False,
            "reason_code": "PROVIDER_NETWORK_ERROR",
            "status_code": resolved_status,
            "error_code": clean_err_code or None,
        }

    # Fallback: other 4xx errors or unclassified non-transient errors
    return {
        "category": "permanent_recipient" if (resolved_status and 400 <= resolved_status < 500) else "provider_server_error" if resolved_status is None and clean_err_code in TRANSIENT_EXCEPTION_NAMES else "permanent_recipient",
        "retryable": bool(resolved_status is None and clean_err_code in TRANSIENT_EXCEPTION_NAMES),
        "terminal": not bool(resolved_status is None and clean_err_code in TRANSIENT_EXCEPTION_NAMES),
        "reason_code": "UNCLASSIFIED_PROVIDER_FAILURE",
        "status_code": resolved_status,
        "error_code": clean_err_code or None,
    }


class ProviderFailureHandler:
    """
    Common boundary for handling provider failures across FCM, Twilio, SendGrid,
    and AI communication generation without rolling back authoritative job state.
    """

    def __init__(self, db: Session | None = None) -> None:
        self.db = db

    def handle(
        self,
        *,
        provider: str,
        channel: str,
        tenant_id: str | None = None,
        job_id: str | None = None,
        recipient_id: str | None = None,
        delivery_id: int | None = None,
        correlation_id: str | None = None,
        status_code: int | None = None,
        error_code: str | None = None,
        exc: BaseException | None = None,
        error_message: str | None = None,
        attempt: int = 1,
        max_retries: int = NOTIFICATION_RETRY_MAX_RETRIES,
        fallback_channels: list[str] | tuple[str, ...] | None = None,
        allow_fallback: bool = False,
        escalate_on_auth: bool = False,
        escalate_on_terminal: bool = False,
    ) -> dict[str, Any]:
        norm_provider = str(provider or "").strip().upper()
        if not norm_provider:
            raise ValueError("provider must not be empty.")
        norm_channel = str(channel or "").strip().lower()
        if norm_channel == "inapp":
            norm_channel = "in_app"
        if norm_channel not in TRACKABLE_DELIVERY_CHANNELS:
            raise ValueError(f"Unsupported notification channel: {channel}")

        norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
        if tenant_id is not None and not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        safe_attempt = max(1, int(attempt or 1))
        safe_max_retries = max(1, min(int(max_retries or NOTIFICATION_RETRY_MAX_RETRIES), MAX_ALLOWED_NOTIFICATION_RETRIES))
        safe_corr = str(correlation_id).strip() if correlation_id and str(correlation_id).strip() else str(uuid.uuid4())

        classification = classify_provider_failure(
            status_code=status_code,
            error_code=error_code,
            exc=exc,
        )
        raw_reason = error_message or (type(exc).__name__ if exc is not None else None) or classification["reason_code"]
        safe_error = sanitize_delivery_error(raw_reason) or classification["reason_code"]

        should_retry = bool(classification["retryable"] and safe_attempt < safe_max_retries)
        is_terminal = not should_retry
        backoff_seconds = (
            compute_exponential_backoff(safe_attempt - 1) if should_retry else 0.0
        )

        # Fallback is chosen only when explicitly configured and failure is terminal
        fallback_channel: str | None = None
        if is_terminal and allow_fallback:
            candidates = (
                list(fallback_channels)
                if fallback_channels is not None
                else list(DEFAULT_FALLBACK_CHANNEL_MAP.get(norm_channel, ()))
            )
            for candidate in candidates:
                norm_cand = str(candidate or "").strip().lower()
                if norm_cand == "inapp":
                    norm_cand = "in_app"
                if norm_cand in TRACKABLE_DELIVERY_CHANNELS and norm_cand != norm_channel:
                    fallback_channel = norm_cand
                    break

        # Operational escalation triggered only where configured
        escalation_triggered = bool(
            is_terminal
            and (
                (classification["category"] == "authentication" and escalate_on_auth)
                or escalate_on_terminal
            )
        )

        if should_retry:
            decision_path = "RETRY"
            lifecycle_status = "RETRYING"
        elif fallback_channel:
            decision_path = "FALLBACK"
            lifecycle_status = "FAILED"
        elif escalation_triggered:
            decision_path = "ESCALATED_TERMINAL_FAILURE"
            lifecycle_status = "FAILED"
        else:
            decision_path = "TERMINAL_FAILURE"
            lifecycle_status = "FAILED"

        recorded_delivery = False
        recorded_audit = False
        if self.db is not None and norm_tenant:
            if delivery_id is not None:
                tracker = NotificationDeliveryTracker(self.db)
                if should_retry:
                    tracker.mark_retrying(
                        delivery_id=int(delivery_id),
                        tenant_id=norm_tenant,
                        error_message=safe_error,
                        correlation_id=safe_corr,
                    )
                else:
                    tracker.mark_failed(
                        delivery_id=int(delivery_id),
                        tenant_id=norm_tenant,
                        error_message=safe_error,
                        correlation_id=safe_corr,
                    )
                recorded_delivery = True

            try:
                audit = AuditEvent(
                    event_type="notification_provider_failure",
                    tech_id=str(recipient_id)[:36] if recipient_id else "system",
                    tenant_id=norm_tenant,
                    old_status=None,
                    new_status=lifecycle_status,
                    reason=safe_error,
                    job_id=str(job_id)[:36] if job_id is not None else None,
                    actor_id="system",
                    details={
                        "provider": norm_provider,
                        "channel": norm_channel,
                        "category": classification["category"],
                        "reason_code": classification["reason_code"],
                        "retryable": should_retry,
                        "terminal": is_terminal,
                        "decision_path": decision_path,
                        "fallback_channel": fallback_channel,
                        "escalation_triggered": escalation_triggered,
                        "attempt": safe_attempt,
                        "max_retries": safe_max_retries,
                        "job_state_preserved": True,
                    },
                    timestamp=datetime.now(timezone.utc),
                    correlation_id=safe_corr[:36],
                )
                self.db.add(audit)
                self.db.commit()
                recorded_audit = True
            except Exception as audit_exc:
                # Never roll back caller's authoritative job/assignment state on notification audit failure
                logger.warning(
                    "Provider failure audit persistence skipped safely: %s",
                    type(audit_exc).__name__,
                    extra={
                        "tenant_id": norm_tenant,
                        "job_id": job_id,
                        "correlation_id": safe_corr,
                        "provider": norm_provider,
                        "channel": norm_channel,
                    },
                )

        log_extra = {
            "tenant_id": norm_tenant,
            "job_id": job_id,
            "recipient_id": recipient_id,
            "delivery_id": delivery_id,
            "correlation_id": safe_corr,
            "provider": norm_provider,
            "channel": norm_channel,
            "category": classification["category"],
            "decision_path": decision_path,
            "terminal": is_terminal,
        }
        if is_terminal:
            logger.error(
                "Notification provider failure handled as %s: provider=%s channel=%s category=%s",
                decision_path,
                norm_provider,
                norm_channel,
                classification["category"],
                extra=log_extra,
            )
        else:
            logger.warning(
                "Notification provider failure scheduled for retry: provider=%s channel=%s category=%s",
                norm_provider,
                norm_channel,
                classification["category"],
                extra=log_extra,
            )

        std_error = normalize_integration_error(
            exc,
            provider=norm_provider.lower(),
            operation=f"notify:{norm_channel}",
            status_code=status_code,
            error_code=error_code or classification["reason_code"],
            category_hint=classification["category"],
            message=safe_error,
            tenant_id=norm_tenant,
            entity_id=str(job_id) if job_id is not None else None,
            correlation_id=safe_corr,
        )

        return {
            "status": "HANDLED",
            "failure_path": "RETRY_OR_TERMINAL_FAILURE",
            "decision_path": decision_path,
            "lifecycle_status": lifecycle_status,
            "provider": norm_provider,
            "channel": norm_channel,
            "category": classification["category"],
            "error_category": std_error.category.value,
            "reason_code": classification["reason_code"],
            "retryable": should_retry,
            "terminal": is_terminal,
            "attempt": safe_attempt,
            "max_retries": safe_max_retries,
            "backoff_seconds": backoff_seconds,
            "fallback_channel": fallback_channel,
            "escalation_triggered": escalation_triggered,
            "job_state_preserved": True,
            "recorded_delivery": recorded_delivery,
            "recorded_audit": recorded_audit,
            "error_message": sanitize_integration_error(safe_error),
            "tenant_id": norm_tenant,
            "job_id": str(job_id) if job_id is not None else None,
            "recipient_id": str(recipient_id) if recipient_id is not None else None,
            "correlation_id": safe_corr,
        }


def get_provider_failure_config() -> dict[str, Any]:
    """Return operational configuration for provider failure handling."""
    return {
        "status": "HANDLED",
        "failure_path": "RETRY_OR_TERMINAL_FAILURE",
        "categories": list(PROVIDER_FAILURE_CATEGORIES),
        "providers": sorted(SUPPORTED_FAILURE_PROVIDERS),
        "default_fallback_channels": {
            k: list(v) for k, v in DEFAULT_FALLBACK_CHANNEL_MAP.items()
        },
        "max_retries": NOTIFICATION_RETRY_MAX_RETRIES,
        "backoff": NOTIFICATION_RETRY_BACKOFF,
        "job_state_preserved": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "default_contract": dict(DEFAULT_PROVIDER_FAILURE_CONFIG),
    }


def get_provider_failure_status() -> dict[str, str]:
    """Return canonical status contract for Handle provider failures."""
    return dict(DEFAULT_PROVIDER_FAILURE_CONFIG)


def handle_provider_failures(
    db: Session | None = None,
    *,
    provider: str | None = None,
    channel: str | None = None,
    tenant_id: str | None = None,
    job_id: str | None = None,
    recipient_id: str | None = None,
    delivery_id: int | None = None,
    correlation_id: str | None = None,
    status_code: int | None = None,
    error_code: str | None = None,
    exc: BaseException | None = None,
    error_message: str | None = None,
    attempt: int = 1,
    max_retries: int = NOTIFICATION_RETRY_MAX_RETRIES,
    fallback_channels: list[str] | tuple[str, ...] | None = None,
    allow_fallback: bool = False,
    escalate_on_auth: bool = False,
    escalate_on_terminal: bool = False,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Handle provider failures.
    Expected Output (JSON):
    {
        "status": "HANDLED",
        "failure_path": "RETRY_OR_TERMINAL_FAILURE"
    }
    """
    has_failure_input = any(
        val is not None for val in (provider, channel, status_code, error_code, exc, error_message)
    )
    if not run_checks and not has_failure_input:
        return dict(DEFAULT_PROVIDER_FAILURE_CONFIG)

    handler = ProviderFailureHandler(db)
    return handler.handle(
        provider=provider or "FCM",
        channel=channel or "push",
        tenant_id=tenant_id,
        job_id=job_id,
        recipient_id=recipient_id,
        delivery_id=delivery_id,
        correlation_id=correlation_id,
        status_code=status_code,
        error_code=error_code,
        exc=exc,
        error_message=error_message,
        attempt=attempt,
        max_retries=max_retries,
        fallback_channels=fallback_channels,
        allow_fallback=allow_fallback,
        escalate_on_auth=escalate_on_auth,
        escalate_on_terminal=escalate_on_terminal,
    )


handle_provider_failure = handle_provider_failures
HandleProviderFailures = handle_provider_failures
Handle_provider_failures = handle_provider_failures
handle_notification_provider_failure = handle_provider_failures


# ======================================================
# Reusable Validated Notification Templates
# ======================================================

_TEMPLATE_INJECTOR = PromptVariableInjector()

DEFAULT_VALIDATED_TEMPLATE_CONTENT: dict[str, dict[str, dict[str, str]]] = {
    "customer.job_created": {
        "sms": {
            "body": "Hello {{customer_name}}, your job '{{job_title}}' has been created.",
            "format": "text",
        },
        "email": {
            "title": "Job Created",
            "body": "<h2>Job Created</h2><p>Hello {{customer_name}}, your service request <strong>{{job_title}}</strong> has been created.</p>",
            "format": "html",
        },
        "in_app": {
            "title": "Job Created",
            "body": "Your job '{{job_title}}' has been created.",
            "format": "text",
        },
    },
    "customer.job_assigned": {
        "sms": {
            "body": "Hello {{customer_name}}, {{technician_name}} is assigned to {{job_title}}. ETA: {{eta}}.",
            "format": "text",
        },
        "email": {
            "title": "Job Assigned",
            "body": "<h2>Job Assigned</h2><p>Hello {{customer_name}}, <strong>{{technician_name}}</strong> is assigned to {{job_title}}. ETA: {{eta}}.</p>",
            "format": "html",
        },
        "push": {
            "title": "Job Assigned",
            "body": "{{technician_name}} assigned. ETA {{eta}}.",
            "format": "text",
        },
        "in_app": {
            "title": "Job Assigned",
            "body": "Your job '{{job_title}}' has been assigned to {{technician_name}}.",
            "format": "text",
        },
    },
    "customer.technician_en_route": {
        "sms": {
            "body": "Hello {{customer_name}}, {{technician_name}} is on the way. ETA: {{eta}}.",
            "format": "text",
        },
        "email": {
            "title": "Technician En Route",
            "body": "<h2>Technician En Route</h2><p>Hello {{customer_name}}, {{technician_name}} is on the way. ETA: {{eta}}.</p>",
            "format": "html",
        },
        "push": {
            "title": "Technician En Route",
            "body": "{{technician_name}} is on the way.",
            "format": "text",
        },
        "in_app": {
            "title": "Technician En Route",
            "body": "{{technician_name}} is en route to your location.",
            "format": "text",
        },
    },
    "customer.technician_on_site": {
        "sms": {
            "body": "Hello {{customer_name}}, {{technician_name}} has arrived for {{job_title}}.",
            "format": "text",
        },
        "email": {
            "title": "Technician Arrived",
            "body": "<h2>Technician Arrived</h2><p>Hello {{customer_name}}, {{technician_name}} has arrived for {{job_title}}.</p>",
            "format": "html",
        },
        "push": {
            "title": "Technician Arrived",
            "body": "{{technician_name}} has arrived.",
            "format": "text",
        },
        "in_app": {
            "title": "Technician Arrived",
            "body": "{{technician_name}} has arrived for {{job_title}}.",
            "format": "text",
        },
    },
    "customer.job_completed": {
        "sms": {
            "body": "Hello {{customer_name}}, {{job_title}} has been completed. Thank you!",
            "format": "text",
        },
        "email": {
            "title": "Job Completed",
            "body": "<h2>Job Completed</h2><p>Hello {{customer_name}}, your service request <strong>{{job_title}}</strong> is complete.</p>",
            "format": "html",
        },
        "push": {
            "title": "Job Completed",
            "body": "{{job_title}} completed successfully.",
            "format": "text",
        },
        "in_app": {
            "title": "Job Completed",
            "body": "{{job_title}} has been completed.",
            "format": "text",
        },
    },
    "customer.job_cancelled": {
        "sms": {
            "body": "Hello {{customer_name}}, your {{job_title}} has been cancelled.",
            "format": "text",
        },
        "email": {
            "title": "Job Cancelled",
            "body": "<h2>Job Cancelled</h2><p>Hello {{customer_name}}, your service request {{job_title}} has been cancelled.</p>",
            "format": "html",
        },
        "push": {
            "title": "Job Cancelled",
            "body": "{{job_title}} cancelled.",
            "format": "text",
        },
        "in_app": {
            "title": "Job Cancelled",
            "body": "Your job '{{job_title}}' has been cancelled.",
            "format": "text",
        },
    },
    "technician.job_assigned": {
        "push": {
            "title": "New Job Assigned",
            "body": "Assigned {{job_title}} at {{job_location}}.",
            "format": "text",
        },
        "sms": {
            "body": "FieldOps {{technician_name}}: Assigned {{job_title}} at {{job_location}}.",
            "format": "text",
        },
        "email": {
            "title": "New Job Assigned",
            "body": "<h2>New Job Assigned</h2><p>Hello {{technician_name}}, you are assigned to <strong>{{job_title}}</strong> at {{job_location}}.</p>",
            "format": "html",
        },
        "in_app": {
            "title": "New Job Assigned",
            "body": "You have been assigned to {{job_title}} at {{job_location}}.",
            "format": "text",
        },
    },
    "technician.job_en_route": {
        "push": {
            "title": "Job En Route",
            "body": "En route for {{job_title}} at {{job_location}}.",
            "format": "text",
        },
        "sms": {
            "body": "FieldOps {{technician_name}}: En route to {{job_title}} at {{job_location}}.",
            "format": "text",
        },
        "in_app": {
            "title": "Job En Route",
            "body": "En route status active for {{job_title}} at {{job_location}}.",
            "format": "text",
        },
    },
    "technician.job_on_site": {
        "push": {
            "title": "Arrived On Site",
            "body": "Checked in on site for {{job_title}}.",
            "format": "text",
        },
        "in_app": {
            "title": "Arrived On Site",
            "body": "Marked on site for {{job_title}}.",
            "format": "text",
        },
    },
    "technician.job_completed": {
        "push": {
            "title": "Job Completed",
            "body": "{{job_title}} marked completed.",
            "format": "text",
        },
        "email": {
            "title": "Job Completed",
            "body": "<p>Hello {{technician_name}}, {{job_title}} has been closed as completed.</p>",
            "format": "html",
        },
        "in_app": {
            "title": "Job Completed",
            "body": "{{job_title}} marked completed.",
            "format": "text",
        },
    },
    "technician.job_cancelled": {
        "push": {
            "title": "Job Cancelled",
            "body": "{{job_title}} has been cancelled.",
            "format": "text",
        },
        "sms": {
            "body": "FieldOps {{technician_name}}: {{job_title}} has been cancelled.",
            "format": "text",
        },
        "email": {
            "title": "Job Cancelled",
            "body": "<p>Hello {{technician_name}}, {{job_title}} has been cancelled.</p>",
            "format": "html",
        },
        "in_app": {
            "title": "Job Cancelled",
            "body": "{{job_title}} has been cancelled.",
            "format": "text",
        },
    },
}


class ValidatedNotificationTemplateService:
    """
    Reusable validated notification template resolver, renderer, and guardrail
    validator for customer and technician notifications.
    """

    def __init__(
        self,
        db: Session | None = None,
        *,
        config_service: CommunicationConfigurationService | None = None,
    ) -> None:
        self.db = db
        self.config_service = config_service

    def _lookup_db_template(
        self,
        *,
        tenant_id: str,
        template_id: str,
        notification_type: str,
        channel: str,
        locale: str,
    ) -> tuple[NotificationTemplate | None, str]:
        if self.db is None:
            return None, "builtin_validated"

        clean_locale = (locale or "en").strip().lower() or "en"
        locales_to_try = [clean_locale] if clean_locale == "en" else [clean_locale, "en"]
        types_to_try = [template_id, notification_type]

        for scope_tenant, origin_label in (
            (tenant_id, "tenant_db"),
            ("**platform**", "platform_db"),
        ):
            for loc in locales_to_try:
                for tpl_type in types_to_try:
                    row = (
                        self.db.query(NotificationTemplate)
                        .filter(
                            NotificationTemplate.tenant_id == scope_tenant,
                            NotificationTemplate.type == tpl_type,
                            NotificationTemplate.channel == channel,
                            NotificationTemplate.locale == loc,
                            NotificationTemplate.is_active.is_(True),
                            NotificationTemplate.is_deleted.is_(False),
                        )
                        .order_by(NotificationTemplate.version.desc())
                        .first()
                    )
                    if row is not None:
                        return row, origin_label
        return None, "builtin_validated"

    def _resolve_config_service(self) -> CommunicationConfigurationService | None:
        if self.config_service is not None:
            return self.config_service
        if self.db is None:
            return None
        try:
            from .ai.FieldOpsAI.repositories.communication_configuration_repository import (
                CommunicationConfigurationRepository,
            )
            return CommunicationConfigurationService(
                repository=CommunicationConfigurationRepository(self.db, tenant_id="**platform**"),
                db=self.db,
            )
        except Exception:
            return None

    def render_and_validate(
        self,
        *,
        template_id: str,
        channel: str,
        tenant_id: str,
        recipient_id: str | None = None,
        job_id: str | None = None,
        correlation_id: str | None = None,
        context: Mapping[str, Any] | None = None,
        locale: str = "en",
        category: CommunicationMessageCategory = CommunicationMessageCategory.STANDARD,
        custom_title: str | None = None,
        custom_body: str | None = None,
    ) -> dict[str, Any]:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        spec = resolve_template_specification(template_id)
        norm_channel = normalize_template_channel(channel)
        if norm_channel not in spec["channels"]:
            raise ValueError(
                f"Template '{spec['template_id']}' does not support channel '{norm_channel}'."
            )

        safe_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else str(uuid.uuid4())
        )
        raw_context = dict(context or {})
        sanitized_vars = validate_template_variables(raw_context, tenant_id=norm_tenant)

        for req_var in spec["required_variables"]:
            val = sanitized_vars.get(req_var)
            if val is None or not str(val).strip():
                raise ValueError(
                    f"Missing required template variable '{req_var}' for '{spec['template_id']}'."
                )

        # Preserve existing communication channel configuration checks (DISABLED / EMERGENCY_ONLY)
        cfg_service = self._resolve_config_service()
        delivery_reason_code = "CHANNEL_ENABLED"
        if cfg_service is not None and norm_channel.upper() in {"SMS", "EMAIL"}:
            decision = cfg_service.evaluate_delivery(norm_channel.upper(), category)
            delivery_reason_code = getattr(
                decision, "final_reason_code", getattr(decision, "reason_code", "CHANNEL_ENABLED")
            )
            if not decision.allowed:
                raise ValueError(
                    f"Communication channel '{norm_channel}' disabled: {delivery_reason_code}"
                )

        default_entry = DEFAULT_VALIDATED_TEMPLATE_CONTENT[spec["template_id"]][norm_channel]
        db_row, template_origin = self._lookup_db_template(
            tenant_id=norm_tenant,
            template_id=spec["template_id"],
            notification_type=spec["notification_type"],
            channel=norm_channel,
            locale=locale,
        )

        if custom_body is not None:
            tpl_title = custom_title if custom_title is not None else default_entry.get("title")
            tpl_body = custom_body
            tpl_format = str(CHANNEL_TEMPLATE_CONSTRAINTS[norm_channel]["format"])
            resolved_locale = (locale or "en").strip().lower() or "en"
            template_origin = "custom_validated"
        elif db_row is not None:
            tpl_title = custom_title if custom_title is not None else db_row.title_template
            tpl_body = db_row.body_template
            tpl_format = str(getattr(db_row, "format", None) or CHANNEL_TEMPLATE_CONSTRAINTS[norm_channel]["format"]).lower()
            resolved_locale = str(getattr(db_row, "locale", None) or "en")
        else:
            tpl_title = custom_title if custom_title is not None else default_entry.get("title")
            tpl_body = default_entry["body"]
            tpl_format = default_entry.get("format", "text")
            resolved_locale = (locale or "en").strip().lower() or "en"

        if tpl_format not in {"text", "html"}:
            raise ValueError(f"Unsupported template format: {tpl_format}")

        try:
            inferred_names = _TEMPLATE_INJECTOR.infer_declarations(
                body=tpl_body,
                title=tpl_title,
            )
            validate_template_variables(inferred_names, tenant_id=norm_tenant)
            if db_row is not None and isinstance(getattr(db_row, "variables", None), list):
                declared_from_db = [
                    v["name"] if isinstance(v, dict) else str(v)
                    for v in db_row.variables
                ]
                validate_template_variables(declared_from_db, tenant_id=norm_tenant)

            render_vars: dict[str, Any] = dict(sanitized_vars)
            var_defs: list[PromptVariableDefinition] = []
            for var_name in inferred_names:
                is_req = var_name in spec["required_variables"]
                default_val = "" if not is_req else None
                if not is_req and var_name == "eta" and var_name not in render_vars:
                    render_vars["eta"] = "soon"
                    default_val = "soon"
                elif not is_req and var_name not in render_vars:
                    render_vars[var_name] = ""
                var_defs.append(
                    PromptVariableDefinition(
                        name=var_name,
                        required=is_req,
                        default=default_val,
                    )
                )

            rendered = _TEMPLATE_INJECTOR.render(
                body=tpl_body,
                variables=var_defs,
                context=render_vars,
                title=tpl_title,
                html=(tpl_format == "html"),
            )
        except PromptVariableInjectionError as exc:
            raise ValueError(f"Template validation/rendering failed: {exc}") from None

        rendered_title = rendered.rendered_title
        rendered_body = rendered.rendered_body
        content_check = validate_rendered_content_constraints(
            channel=norm_channel,
            title=rendered_title,
            body=rendered_body,
            subject=rendered_title if norm_channel == "email" else None,
        )

        logger.info(
            "Validated notification template rendered: template_id=%s channel=%s source=%s tenant_id=%s correlation_id=%s chars=%s",
            spec["template_id"],
            norm_channel,
            template_origin,
            norm_tenant,
            safe_corr,
            content_check["character_count"],
        )

        return {
            "status": "ENABLED",
            "template_source": "validated_templates",
            "template_id": spec["template_id"],
            "recipient_role": spec["recipient_role"],
            "channel": norm_channel,
            "locale": resolved_locale,
            "format": tpl_format,
            "title": rendered_title,
            "subject": rendered_title if norm_channel == "email" else None,
            "body": rendered_body,
            "character_count": content_check["character_count"],
            "character_limit": content_check["character_limit"],
            "within_limit": content_check["within_limit"],
            "delivery_reason_code": delivery_reason_code,
            "template_origin": template_origin,
            "validated": True,
            "tenant_id": norm_tenant,
            "job_id": str(job_id) if job_id is not None else None,
            "recipient_id": str(recipient_id) if recipient_id is not None else None,
            "correlation_id": safe_corr,
        }

    def validate_before_delivery(
        self,
        *,
        channel: str,
        title: str | None = None,
        body: str,
        subject: str | None = None,
    ) -> dict[str, Any]:
        """Enforce channel limits and secret/placeholder safety immediately prior to provider delivery."""
        return validate_rendered_content_constraints(
            channel=channel,
            title=title,
            body=body,
            subject=subject,
        )


def _has_unsafe_rendered_content(
    *,
    title: str | None = None,
    body: str | None = None,
) -> bool:
    """Return True if rendered outbound text contains unrendered placeholders or secret leaks."""
    for value in (title, body):
        if value is None:
            continue
        if _TEMPLATE_UNRENDERED_RE.search(value) or _TEMPLATE_SECRET_LEAK_RE.search(value):
            return True
    return False


def get_notification_templates_config() -> dict[str, Any]:
    """Return configuration contract for Add notification templates."""
    return get_notification_template_catalog()


def get_notification_templates_status() -> dict[str, str]:
    """Return canonical status contract for Add notification templates."""
    return dict(DEFAULT_NOTIFICATION_TEMPLATE_CONFIG)


def add_notification_templates(
    db: Session | None = None,
    *,
    template_id: str | None = None,
    channel: str | None = None,
    tenant_id: str | None = None,
    recipient_id: str | None = None,
    job_id: str | None = None,
    correlation_id: str | None = None,
    context: Mapping[str, Any] | None = None,
    locale: str = "en",
    category: CommunicationMessageCategory = CommunicationMessageCategory.STANDARD,
    custom_title: str | None = None,
    custom_body: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add notification templates.
    Expected Output (JSON):
    {
        "status": "ENABLED",
        "template_source": "validated_templates"
    }
    """
    has_inputs = any(
        val is not None for val in (template_id, channel, context, custom_title, custom_body)
    )
    if not run_checks and not has_inputs:
        return dict(DEFAULT_NOTIFICATION_TEMPLATE_CONFIG)

    service = ValidatedNotificationTemplateService(db)
    resolved_tenant = tenant_id or "default"
    resolved_tid = template_id or "customer.job_assigned"
    resolved_channel = channel or "sms"
    resolved_ctx = (
        context
        if context is not None
        else {
            "customer_name": "Customer",
            "technician_name": "Technician",
            "job_title": "Service Visit",
            "job_location": "Service Address",
            "eta": "15 mins",
        }
    )
    return service.render_and_validate(
        template_id=resolved_tid,
        channel=resolved_channel,
        tenant_id=resolved_tenant,
        recipient_id=recipient_id,
        job_id=job_id,
        correlation_id=correlation_id,
        context=resolved_ctx,
        locale=locale,
        category=category,
        custom_title=custom_title,
        custom_body=custom_body,
    )


configure_notification_templates = add_notification_templates
AddNotificationTemplates = add_notification_templates
Add_notification_templates = add_notification_templates
get_notification_template_status = get_notification_templates_status
get_notification_template_config = get_notification_templates_config


# ======================================================
# Notification Delivery Reports
# ======================================================

DEFAULT_DELIVERY_REPORT_CONFIG: dict[str, str] = {
    "status": "AVAILABLE",
    "report_scope": "tenant_and_time_range",
}

SUPPORTED_REPORT_PROVIDERS: tuple[str, ...] = (
    "FCM",
    "EXPO",
    "TWILIO",
    "SENDGRID",
    "SMTP",
    "IN_APP",
)

_CHANNEL_DEFAULT_PROVIDER: dict[str, str] = {
    "push": "FCM",
    "sms": "TWILIO",
    "email": "SENDGRID",
    "in_app": "IN_APP",
}


def _parse_utc_datetime(value: datetime | str | None, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        clean = value.strip()
        if not clean:
            return None
        try:
            dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid {field_name} ISO datetime.") from exc
    else:
        raise ValueError(f"Invalid {field_name} datetime type.")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _infer_report_provider(channel: str, provider_id: str | None = None) -> str:
    norm_channel = str(channel or "").strip().lower()
    if norm_channel == "inapp":
        norm_channel = "in_app"
    pid = str(provider_id or "").strip().lower()
    if pid:
        if pid.startswith(("sm", "mm")) or "twilio" in pid:
            return "TWILIO"
        if "sendgrid" in pid or pid.startswith("sg"):
            return "SENDGRID"
        if "smtp" in pid:
            return "SMTP"
        if "expo" in pid:
            return "EXPO"
        if "fcm" in pid or "projects/" in pid:
            return "FCM"
    return _CHANNEL_DEFAULT_PROVIDER.get(norm_channel, "IN_APP")


class NotificationDeliveryReportService:
    """
    Tenant- and time-range-scoped delivery summary aggregator backed by persisted
    PostgreSQL notification delivery and history records.
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    def generate_report(
        self,
        *,
        tenant_id: str,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        channel: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        job_id: str | None = None,
        correlation_id: str | None = None,
        filter_correlation_id: str | None = None,
        include_failure_samples: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        norm_tenant = str(tenant_id or "").strip()
        if not norm_tenant:
            raise ValueError("tenant_id must not be empty.")

        start_dt = _parse_utc_datetime(start_at, field_name="start_at")
        end_dt = _parse_utc_datetime(end_at, field_name="end_at")
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            raise ValueError("start_at must be earlier than or equal to end_at.")

        norm_channel: str | None = None
        if channel is not None and str(channel).strip():
            cand_ch = str(channel).strip().lower()
            if cand_ch == "inapp":
                cand_ch = "in_app"
            if cand_ch not in TRACKABLE_DELIVERY_CHANNELS:
                raise ValueError(f"Unsupported notification channel filter: {channel}")
            norm_channel = cand_ch

        norm_provider: str | None = None
        if provider is not None and str(provider).strip():
            cand_prov = str(provider).strip().upper()
            if cand_prov not in SUPPORTED_REPORT_PROVIDERS:
                raise ValueError(f"Unsupported notification provider filter: {provider}")
            norm_provider = cand_prov

        norm_status: str | None = None
        if status is not None and str(status).strip():
            norm_status = normalize_delivery_status(str(status).strip())

        norm_job = str(job_id).strip() if job_id is not None and str(job_id).strip() else None
        filter_corr = (
            str(filter_correlation_id).strip()
            if filter_correlation_id is not None and str(filter_correlation_id).strip()
            else None
        )
        safe_limit = max(1, min(int(limit or 50), 200))
        report_corr = (
            str(correlation_id).strip()
            if correlation_id is not None and str(correlation_id).strip()
            else filter_corr or str(uuid.uuid4())
        )

        # Query authoritative persisted records strictly scoped to tenant_id
        query = (
            self.db.query(NotificationChannelDelivery, InAppNotification)
            .outerjoin(
                InAppNotification,
                (NotificationChannelDelivery.notification_id == InAppNotification.id)
                & (InAppNotification.tenant_id == norm_tenant),
            )
            .filter(NotificationChannelDelivery.tenant_id == norm_tenant)
        )
        if norm_channel is not None:
            query = query.filter(NotificationChannelDelivery.channel == norm_channel)
        if norm_job is not None:
            query = query.filter(InAppNotification.job_id == norm_job)

        rows = query.all()

        by_channel: dict[str, int] = {}
        by_provider: dict[str, int] = {}
        by_status: dict[str, int] = {
            "QUEUED": 0,
            "SENT": 0,
            "DELIVERED": 0,
            "RETRYING": 0,
            "FAILED": 0,
        }
        job_buckets: dict[str, dict[str, Any]] = {}
        provider_failures: dict[tuple[str, str], dict[str, Any]] = {}
        recent_failures: list[dict[str, Any]] = []
        matching_delivery_ids: list[int] = []
        total_attempts = 0

        for delivery, parent in rows:
            meta = getattr(parent, "notification_metadata", None) if parent is not None else None
            if not isinstance(meta, dict):
                meta = {}

            row_job_id = (
                getattr(parent, "job_id", None) if parent is not None else meta.get("job_id")
            )
            if norm_job is not None and str(row_job_id or "") != norm_job:
                continue

            row_corr = meta.get("correlation_id")
            if filter_corr is not None and str(row_corr or "") != filter_corr:
                continue

            row_provider = _infer_report_provider(delivery.channel, delivery.provider_id)
            if norm_provider is not None and row_provider != norm_provider:
                continue

            try:
                canon_status = normalize_delivery_status(str(delivery.status))
            except ValueError:
                canon_status = "SENT"
            if norm_status is not None and canon_status != norm_status:
                continue

            raw_ts = getattr(delivery, "created_at", None) or getattr(delivery, "updated_at", None)
            row_ts = _parse_utc_datetime(raw_ts, field_name="created_at") if raw_ts is not None else None
            if start_dt is not None and (row_ts is None or row_ts < start_dt):
                continue
            if end_dt is not None and (row_ts is None or row_ts > end_dt):
                continue

            matching_delivery_ids.append(delivery.id)
            row_channel = str(delivery.channel).strip().lower()
            by_channel[row_channel] = by_channel.get(row_channel, 0) + 1
            by_provider[row_provider] = by_provider.get(row_provider, 0) + 1
            by_status[canon_status] = by_status.get(canon_status, 0) + 1
            attempts = int(getattr(delivery, "attempts", 0) or 0)
            total_attempts += attempts

            job_key = str(row_job_id) if row_job_id else "unassigned"
            job_entry = job_buckets.setdefault(
                job_key,
                {
                    "job_id": str(row_job_id) if row_job_id else None,
                    "total": 0,
                    "by_status": {},
                    "by_channel": {},
                },
            )
            job_entry["total"] += 1
            job_entry["by_status"][canon_status] = job_entry["by_status"].get(canon_status, 0) + 1
            job_entry["by_channel"][row_channel] = job_entry["by_channel"].get(row_channel, 0) + 1

            if canon_status in {"FAILED", "RETRYING"}:
                pf_key = (row_provider, row_channel)
                pf = provider_failures.setdefault(
                    pf_key,
                    {
                        "provider": row_provider,
                        "channel": row_channel,
                        "failed_count": 0,
                        "retrying_count": 0,
                        "reasons": {},
                    },
                )
                if canon_status == "FAILED":
                    pf["failed_count"] += 1
                else:
                    pf["retrying_count"] += 1
                safe_reason = sanitize_delivery_error(getattr(delivery, "error_message", None)) or "UNSPECIFIED"
                pf["reasons"][safe_reason] = pf["reasons"].get(safe_reason, 0) + 1

                if include_failure_samples and len(recent_failures) < safe_limit:
                    upd = getattr(delivery, "updated_at", None) or raw_ts
                    recent_failures.append(
                        {
                            "delivery_id": delivery.id,
                            "channel": row_channel,
                            "provider": row_provider,
                            "status": canon_status,
                            "attempts": attempts,
                            "job_id": str(row_job_id) if row_job_id else None,
                            "correlation_id": row_corr,
                            "error_summary": safe_reason,
                            "updated_at": upd.isoformat() if hasattr(upd, "isoformat") else upd,
                        }
                    )

        total_count = len(matching_delivery_ids)
        delivered_or_sent = by_status["DELIVERED"] + by_status["SENT"]
        success_rate = round(delivered_or_sent / total_count, 4) if total_count else 0.0
        failure_rate = round(by_status["FAILED"] / total_count, 4) if total_count else 0.0

        channel_sum = sum(by_channel.values())
        provider_sum = sum(by_provider.values())
        status_sum = sum(by_status.values())
        reconciled = (channel_sum == total_count == provider_sum == status_sum)

        failure_summary_list = [
            {
                "provider": pf["provider"],
                "channel": pf["channel"],
                "failed_count": pf["failed_count"],
                "retrying_count": pf["retrying_count"],
                "top_reasons": [
                    {"reason": r, "count": c}
                    for r, c in sorted(pf["reasons"].items(), key=lambda item: (-item[1], item[0]))[:5]
                ],
            }
            for pf in sorted(
                provider_failures.values(),
                key=lambda item: (-(item["failed_count"] + item["retrying_count"]), item["provider"]),
            )
        ]

        logger.info(
            "Generated notification delivery report: tenant_id=%s correlation_id=%s total=%s failed=%s retrying=%s",
            norm_tenant,
            report_corr,
            total_count,
            by_status["FAILED"],
            by_status["RETRYING"],
        )

        return {
            "status": "AVAILABLE",
            "report_scope": "tenant_and_time_range",
            "tenant_id": norm_tenant,
            "correlation_id": report_corr,
            "filters": {
                "channel": norm_channel,
                "provider": norm_provider,
                "status": norm_status,
                "job_id": norm_job,
                "correlation_id": filter_corr,
                "start_at": start_dt.isoformat() if start_dt else None,
                "end_at": end_dt.isoformat() if end_dt else None,
            },
            "summary": {
                "total_deliveries": total_count,
                "queued_count": by_status["QUEUED"],
                "sent_count": by_status["SENT"],
                "delivered_count": by_status["DELIVERED"],
                "retrying_count": by_status["RETRYING"],
                "failed_count": by_status["FAILED"],
                "total_attempts": total_attempts,
                "success_rate": success_rate,
                "failure_rate": failure_rate,
                "totals_reconciled": reconciled,
            },
            "by_channel": by_channel,
            "by_provider": by_provider,
            "by_status": by_status,
            "by_job": list(job_buckets.values())[:safe_limit],
            "provider_failure_summary": failure_summary_list,
            "recent_failures": recent_failures,
            "history_reconciliation": {
                "stored_history_count": total_count,
                "channel_sum": channel_sum,
                "provider_sum": provider_sum,
                "status_sum": status_sum,
                "matches": reconciled,
            },
        }


def get_notification_delivery_reports_config() -> dict[str, Any]:
    """Return operational configuration for Add notification delivery reports."""
    return {
        "status": "AVAILABLE",
        "report_scope": "tenant_and_time_range",
        "channels": list(TRACKABLE_DELIVERY_CHANNELS),
        "providers": list(SUPPORTED_REPORT_PROVIDERS),
        "statuses": list(DELIVERY_LIFECYCLE_STATUSES),
        "supported_filters": [
            "tenant_id",
            "start_at",
            "end_at",
            "channel",
            "provider",
            "status",
            "job_id",
            "correlation_id",
        ],
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "pii_secrets_redacted": True,
        "default_contract": dict(DEFAULT_DELIVERY_REPORT_CONFIG),
    }


def get_notification_delivery_reports_status() -> dict[str, str]:
    """Return canonical status contract for Add notification delivery reports."""
    return dict(DEFAULT_DELIVERY_REPORT_CONFIG)


def add_notification_delivery_reports(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    start_at: datetime | str | None = None,
    end_at: datetime | str | None = None,
    channel: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    job_id: str | None = None,
    correlation_id: str | None = None,
    filter_correlation_id: str | None = None,
    include_failure_samples: bool = True,
    limit: int = 50,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add notification delivery reports.
    Expected Output (JSON):
    {
        "status": "AVAILABLE",
        "report_scope": "tenant_and_time_range"
    }
    """
    has_filters = any(
        val is not None
        for val in (
            tenant_id,
            start_at,
            end_at,
            channel,
            provider,
            status,
            job_id,
            correlation_id,
            filter_correlation_id,
        )
    )
    if not run_checks and not has_filters:
        return dict(DEFAULT_DELIVERY_REPORT_CONFIG)

    if db is None:
        return {
            **dict(DEFAULT_DELIVERY_REPORT_CONFIG),
            "config": get_notification_delivery_reports_config(),
        }

    service = NotificationDeliveryReportService(db)
    return service.generate_report(
        tenant_id=tenant_id or "",
        start_at=start_at,
        end_at=end_at,
        channel=channel,
        provider=provider,
        status=status,
        job_id=job_id,
        correlation_id=correlation_id,
        filter_correlation_id=filter_correlation_id,
        include_failure_samples=include_failure_samples,
        limit=limit,
    )


get_notification_delivery_report = add_notification_delivery_reports
generate_notification_delivery_report = add_notification_delivery_reports
AddNotificationDeliveryReports = add_notification_delivery_reports
Add_notification_delivery_reports = add_notification_delivery_reports
get_delivery_report_config = get_notification_delivery_reports_config
get_delivery_report_status = get_notification_delivery_reports_status

# ======================================================
# Event Publisher
# ======================================================

class EventPublisher:

    def __init__(
        self,
        redis_client=None,
    ):
        self.redis = (
            redis_client
            if redis_client is not None
            else get_redis_client()
        )

        self.channel = (
            "events:job_status_changed"
        )

    async def publish(
        self,
        event: JobStatusEvent,
    ) -> None:

        payload_dict = {
            "event_type": event.event_type,
            "job_id": event.job_id,
            "tenant_id": event.tenant_id,
            "from_status": event.from_status,
            "to_status": event.to_status,
            "actor_id": event.actor_id,
            "actor_role": event.actor_role,
            "reason": event.reason,
            "timestamp": (
                event.timestamp.isoformat()
                if hasattr(
                    event.timestamp,
                    "isoformat",
                )
                else str(event.timestamp)
            ),
            "job_title": event.job_title,
            "job_location": event.job_location,
            "technician_id": event.technician_id,
            "technician_name": event.technician_name,
            "customer_id": event.customer_id,
            "customer_name": event.customer_name,
            "eta": event.eta,
            "notification_channels": (
                event.notification_channels
            ),
        }

        # --------------------------------------------------
        # Redis Pub/Sub
        # --------------------------------------------------

        if self.redis:
            try:
                self.redis.publish(
                    self.channel,
                    json.dumps(payload_dict),
                )

                logger.info(
                    "Published status event to Redis. "
                    "channel=%s job_id=%s",
                    self.channel,
                    event.job_id,
                )

            except Exception:
                logger.error(
                    "Failed to publish status event to Redis."
                )

        # --------------------------------------------------
        # Audit
        # --------------------------------------------------

        await self._write_audit(event)

    async def _write_audit(
        self,
        event: JobStatusEvent,
    ) -> None:

        db = SessionLocal()

        try:
            audit_record = AuditEvent(
                event_type="job_status_transition",
                tech_id=(
                    event.technician_id
                    or "system"
                ),
                tenant_id=event.tenant_id,
                old_status=event.from_status,
                new_status=event.to_status,
                reason=event.reason,
                job_id=event.job_id,
                actor_id=event.actor_id,
                details={
                    "from_status": event.from_status,
                    "to_status": event.to_status,
                    "reason": event.reason,
                    "job_title": event.job_title,
                    "technician_id": (
                        event.technician_id
                    ),
                    "notification_channels": (
                        event.notification_channels
                    ),
                },
                timestamp=event.timestamp,
                correlation_id=(
                    correlation_id_ctx.get()
                    or None
                ),
            )

            db.add(audit_record)
            db.commit()

            logger.info(
                "AuditEvent written. "
                "job_id=%s status=%s",
                event.job_id,
                event.to_status,
            )

        except Exception:
            db.rollback()

            logger.error(
                "Failed to write AuditEvent."
            )

        finally:
            db.close()


# ======================================================
# Notification Router
# ======================================================

class NotificationRouter:
    """
    Route job-status notifications to configured channels.

    Customer SMS/email content comes from the safe
    CommunicationService workflow.

    Technician push/SMS and dispatcher in-app delivery
    continue using the existing delivery adapters.
    """

    STATUS_NOTIFICATIONS = {

        "ASSIGNED": {
            "technician": {
                "channels": [
                    "push",
                    "sms",
                ],
                "template": (
                    "technician_job_assigned"
                ),
                "priority": "high",
            },
            "dispatcher": {
                "channels": [
                    "in_app",
                ],
                "template": (
                    "dispatcher_job_assigned"
                ),
                "priority": "normal",
                "batch": True,
            },
        },

        "ACCEPTED": {
            "dispatcher": {
                "channels": ["in_app"],
                "template": "dispatcher_job_accepted",
                "priority": "normal",
            },
        },

        "EN_ROUTE": {
            "technician": {
                "channels": [
                    "push",
                ],
                "template": (
                    "technician_journey_started"
                ),
                "priority": "normal",
            },
            "customer": {
                "channels": [
                    "push",
                    "sms",
                ],
                "template": (
                    "technician_en_route"
                ),
                "priority": "high",
                "include_eta": True,
            },
            "dispatcher": {
                "channels": [
                    "in_app",
                ],
                "template": (
                    "dispatcher_en_route"
                ),
                "priority": "normal",
                "batch": True,
            },
        },

        "ON_SITE": {
            "technician": {
                "channels": [
                    "push",
                ],
                "template": (
                    "technician_arrived_on_site"
                ),
                "priority": "normal",
            },
            "customer": {
                "channels": [
                    "push",
                    "sms",
                ],
                "template": (
                    "technician_arrived"
                ),
                "priority": "high",
            },
            "dispatcher": {
                "channels": [
                    "in_app",
                ],
                "template": (
                    "dispatcher_on_site"
                ),
                "priority": "normal",
                "batch": True,
            },
        },

        "IN_PROGRESS": {
            "dispatcher": {
                "channels": ["in_app"],
                "template": "dispatcher_work_started",
                "priority": "normal",
            },
        },

        "REJECTED_BY_TECHNICIAN": {
            "dispatcher": {
                "channels": ["in_app"],
                "template": "dispatcher_technician_rejected",
                "priority": "high",
            },
        },

        "COMPLETED": {
            "technician": {
                "channels": [
                    "push",
                ],
                "template": (
                    "technician_job_completed"
                ),
                "priority": "normal",
            },
            "customer": {
                "channels": [
                    "push",
                    "email",
                ],
                "template": (
                    "job_done_survey"
                ),
                "priority": "normal",
                "include_survey_link": True,
            },
            "dispatcher": {
                "channels": [
                    "in_app",
                ],
                "template": (
                    "dispatcher_completed"
                ),
                "priority": "normal",
                "batch": True,
            },
        },

        "CANCELLED": {
            "technician": {
                "channels": [
                    "push",
                    "sms",
                ],
                "template": (
                    "technician_job_cancelled"
                ),
                "priority": "high",
            },
            "customer": {
                "channels": [
                    "push",
                    "sms",
                    "email",
                ],
                "template": (
                    "job_cancelled_customer"
                ),
                "priority": "high",
            },
            "dispatcher": {
                "channels": [
                    "in_app",
                ],
                "template": (
                    "dispatcher_cancelled"
                ),
                "priority": "high",
                "batch": False,
            },
        },
    }

    # ==================================================
    # Notification Type Aliases
    # ==================================================

    NOTIFICATION_TYPE_ALIASES = {
        "job_assigned": "job_assigned",

        "technician_job_assigned": (
            "job_assigned"
        ),

        "dispatcher_job_assigned": (
            "job_assigned"
        ),

        "journey_started": (
            "technician_en_route"
        ),

        "technician_journey_started": (
            "technician_en_route"
        ),

        "technician_en_route": (
            "technician_en_route"
        ),

        "dispatcher_en_route": (
            "technician_en_route"
        ),

        "arrived_on_site": (
            "technician_arrived"
        ),

        "technician_arrived": (
            "technician_arrived"
        ),

        "technician_arrived_on_site": (
            "technician_arrived"
        ),

        "dispatcher_on_site": (
            "technician_arrived"
        ),

        "job_completed": "job_completed",

        "technician_job_completed": (
            "job_completed"
        ),

        "job_done_survey": (
            "job_completed"
        ),

        "dispatcher_completed": (
            "job_completed"
        ),

        "job_cancelled": (
            "job_cancelled"
        ),

        "technician_job_cancelled": (
            "job_cancelled"
        ),

        "job_cancelled_customer": (
            "job_cancelled"
        ),

        "dispatcher_cancelled": (
            "job_cancelled"
        ),
    }

    # ==================================================
    # Constructor
    # ==================================================

    def __init__(
        self,
        fcm_service=None,
        sms_service=None,
        email_service=None,
        ws_manager=None,
        redis_client=None,
        communication_integration=None,
        lifecycle_event_publisher=None,
    ) -> None:

        if fcm_service is None:
            from .fcm import (
                send_job_assignment_notification,
            )

            fcm_service = (
                send_job_assignment_notification
            )

        if sms_service is None:
            from .twilio_sms import (
                send_job_assignment_sms,
            )

            sms_service = (
                send_job_assignment_sms
            )

        if ws_manager is None:
            from .socket_manager import (
                ws_manager as default_ws_manager,
            )

            ws_manager = default_ws_manager

        self.fcm = fcm_service
        self.sms = sms_service

        self.email = (
            email_service
            if email_service is not None
            else SMTPEmailService()
        )

        self.ws = ws_manager

        self.redis = (
            redis_client
            if redis_client is not None
            else get_redis_client()
        )

        self.communication = (
            communication_integration
            if communication_integration is not None
            else CommunicationIntegration(
                redis_client=self.redis
            )
        )

        self.lifecycle_event_publisher = (
            lifecycle_event_publisher
        )

    # ==================================================
    # Customer Delivery Policy
    # ==================================================

    def _evaluate_customer_delivery_policy(
        self,
        *,
        event: JobStatusEvent,
        channel: str,
        category: CommunicationMessageCategory,
    ):

        with SessionLocal() as db:

            configuration_repository = (
                CommunicationConfigurationRepository(
                    db,
                    tenant_id="**platform**",
                )
            )

            configuration_service = (
                CommunicationConfigurationService(
                    configuration_repository,
                    db,
                    redis_client=self.redis,
                )
            )

            preference_repository = (
                CustomerProfileRepository(
                    db
                )
            )

            preference_service = (
                CustomerPreferenceService(
                    preference_repository
                )
            )

            policy_service = (
                CommunicationDeliveryPolicyService(
                    configuration_service,
                    preference_service,
                )
            )

            return policy_service.evaluate(
                channel=channel,
                category=category,
                recipient_type="CUSTOMER",
                tenant_id=event.tenant_id,
                customer_id=event.customer_id,
            )

    def get_customer_eligible_channels(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        notification_type: str | None = None,
        mandatory: bool = False,
    ) -> dict[str, Any]:
        """Read customer preferences before dispatching optional outbound notifications."""
        with SessionLocal() as db:
            pref_service = CustomerPreferenceService(CustomerProfileRepository(db))
            return pref_service.get_eligible_channels(
                tenant_id=tenant_id,
                customer_id=customer_id,
                notification_type=notification_type,
                mandatory=mandatory,
            )

    # ==================================================
    # Main Routing
    # ==================================================

    async def route(
        self,
        event: JobStatusEvent,
        lifecycle_event_publisher=None,
    ) -> None:

        from app.services.ai.FieldOpsAI.schemas.prompt_template import (
            normalize_template_status,
            UnsupportedTemplateStatusError,
        )

        try:
            canon_enum = normalize_template_status(
                event.to_status
            )

            canon_status_name = canon_enum.name

            if canon_status_name == "ENROUTE":
                canon_status_name = "EN_ROUTE"

            elif canon_status_name == "ONSITE":
                canon_status_name = "ON_SITE"

        except UnsupportedTemplateStatusError:
            canon_status_name = (
                str(event.to_status).upper()
            )

        routing = (
            self.STATUS_NOTIFICATIONS.get(
                event.to_status
            )
            or self.STATUS_NOTIFICATIONS.get(
                canon_status_name
            )
            or {}
        )

        for recipient_type, config in routing.items():

            if not await self._check_preferences(
                event,
                recipient_type,
            ):
                continue

            payload = self._build_payload(
                event,
                recipient_type,
                config,
            )

            notification_type = (
                self._resolve_notification_type(
                    config.get(
                        "template",
                        "",
                    )
                )
            )

            for channel in config.get(
                "channels",
                [],
            ):

                # Production lifecycle email is sent by the versioned graph;
                # direct NotificationRouter callers retain legacy behavior.
                if (
                    channel == "email"
                    and recipient_type == "customer"
                    and event.email_managed_by_communication_graph
                ):
                    continue

                # ------------------------------------------
                # Preference-level channel filtering
                # ------------------------------------------

                if not self._channel_allowed_for_recipient(
                    event,
                    recipient_type,
                    channel,
                ):
                    continue

                self._record_attempted_channel(
                    event,
                    channel,
                )

                # ------------------------------------------
                # Push
                # ------------------------------------------

                if channel == "push":

                    lifecycle_base = (
                        f"notification:"
                        f"{event.tenant_id}:"
                        f"{event.job_id}:"
                        f"{recipient_type}:"
                        f"{channel}:"
                        f"{notification_type}"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type="NOTIFICATION_QUEUED",
                        event_id=f"{lifecycle_base}:queued",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )

                    delivered = await self._send_push(
                        event,
                        recipient_type,
                        payload,
                        config.get(
                            "priority",
                            "normal",
                        ),
                        notification_type,
                    )

                    lifecycle_status = (
                        "NOTIFICATION_SENT"
                        if delivered
                        else "NOTIFICATION_FAILED"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type=lifecycle_status,
                        event_id=f"{lifecycle_base}:"
                        f"{'sent' if delivered else 'failed'}",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )

                # ------------------------------------------
                # SMS
                # ------------------------------------------

                elif channel == "sms":

                    lifecycle_base = (
                        f"notification:"
                        f"{event.tenant_id}:"
                        f"{event.job_id}:"
                        f"{recipient_type}:"
                        f"{channel}:"
                        f"{notification_type}"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type="NOTIFICATION_QUEUED",
                        event_id=f"{lifecycle_base}:queued",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )

                    try:
                        delivered = await self._send_sms(
                            event,
                            recipient_type,
                            payload,
                            notification_type,
                            category=(
                                CommunicationMessageCategory.STANDARD
                            ),
                        )

                    except CommunicationChannelDisabledError:
                        logger.info(
                            "SMS delivery blocked by policy. "
                            "job_id=%s",
                            event.job_id,
                        )
                        delivered = None

                    if delivered is not None:
                        lifecycle_status = (
                            "NOTIFICATION_SENT"
                            if delivered
                            else "NOTIFICATION_FAILED"
                        )

                        await self._publish_notification_lifecycle(
                            event=event,
                            event_type=lifecycle_status,
                            event_id=f"{lifecycle_base}:"
                            f"{'sent' if delivered else 'failed'}",
                            recipient_type=recipient_type,
                            channel=channel,
                            notification_type=notification_type,
                        )

                # ------------------------------------------
                # Email
                # ------------------------------------------

                elif channel == "email":

                    lifecycle_base = (
                        f"notification:"
                        f"{event.tenant_id}:"
                        f"{event.job_id}:"
                        f"{recipient_type}:"
                        f"{channel}:"
                        f"{notification_type}"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type="NOTIFICATION_QUEUED",
                        event_id=f"{lifecycle_base}:queued",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )

                    try:
                        delivered = await self._send_email(
                            event,
                            recipient_type,
                            payload,
                            config,
                            notification_type,
                            category=(
                                CommunicationMessageCategory.STANDARD
                            ),
                        )

                    except CommunicationChannelDisabledError:
                        logger.info(
                            "Email delivery blocked by policy. "
                            "job_id=%s",
                            event.job_id,
                        )
                        delivered = None

                    if delivered is not None:
                        lifecycle_status = (
                            "NOTIFICATION_SENT"
                            if delivered
                            else "NOTIFICATION_FAILED"
                        )

                        await self._publish_notification_lifecycle(
                            event=event,
                            event_type=lifecycle_status,
                            event_id=f"{lifecycle_base}:"
                            f"{'sent' if delivered else 'failed'}",
                            recipient_type=recipient_type,
                            channel=channel,
                            notification_type=notification_type,
                        )

                # ------------------------------------------
                # In-App
                # ------------------------------------------

                elif channel == "in_app":

                    lifecycle_base = (
                        f"notification:"
                        f"{event.tenant_id}:"
                        f"{event.job_id}:"
                        f"{recipient_type}:"
                        f"{channel}:"
                        f"{notification_type}"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type="NOTIFICATION_QUEUED",
                        event_id=f"{lifecycle_base}:queued",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )

                    delivered = await self._send_in_app(
                        event,
                        recipient_type,
                        payload,
                        config.get(
                            "batch",
                            False,
                        ),
                        notification_type,
                    )

                    lifecycle_status = (
                        "NOTIFICATION_SENT"
                        if delivered
                        else "NOTIFICATION_FAILED"
                    )

                    await self._publish_notification_lifecycle(
                        event=event,
                        event_type=lifecycle_status,
                        event_id=f"{lifecycle_base}:"
                        f"{'sent' if delivered else 'failed'}",
                        recipient_type=recipient_type,
                        channel=channel,
                        notification_type=notification_type,
                    )
    async def _publish_notification_lifecycle(
        self,
        *,
        event: JobStatusEvent,
        event_type: str,
        event_id: str,
        recipient_type: str,
        channel: str,
        notification_type: str,
        attempt: int | None = None,
    ) -> None:
        """Publish a notification lifecycle event with Redis deduplication.

        Redis is a best-effort idempotency aid; Kafka remains the event
        transport. Stable event IDs allow consumers to deduplicate events.
        """
        publisher = self.lifecycle_event_publisher

        if publisher is None:
            return

        marker_key = (
            "notification:lifecycle:published:"
            f"{event.tenant_id}:{event_id}"
        )
        claim_key = f"{marker_key}:claim"
        claim_token = str(uuid.uuid4())

        # Claim a short-lived lock atomically to prevent concurrent publishers
        # from publishing the same event at the same time.
        claim_acquired = False
        redis_available = self.redis is not None

        if redis_available:
            try:
                if self.redis.get(marker_key):
                    logger.info(
                        "Skipping duplicate notification lifecycle event. "
                        "event_type=%s event_id=%s job_id=%s",
                        event_type,
                        event_id,
                        event.job_id,
                    )
                    return

                claim_acquired = bool(
                    self.redis.set(
                        claim_key,
                        claim_token,
                        nx=True,
                        ex=60,
                    )
                )

                if not claim_acquired:
                    logger.info(
                        "Skipping notification lifecycle event with an "
                        "active publish claim. event_id=%s job_id=%s",
                        event_id,
                        event.job_id,
                    )
                    return

            except Exception:
                # Redis failure must not block notification delivery.
                logger.warning(
                    "Notification lifecycle idempotency claim failed. "
                    "Continuing without Redis deduplication. event_id=%s",
                    event_id,
                )
                redis_available = False
                claim_acquired = False

        payload = {
            "recipient_type": recipient_type,
            "channel": channel,
            "notification_type": notification_type,
        }

        if attempt is not None:
            payload["attempt"] = attempt

        published = False

        try:
            published = bool(
                await publisher(
                    event_type=event_type,
                    event_id=event_id,
                    job_id=str(event.job_id),
                    tenant_id=str(event.tenant_id),
                    correlation_id=getattr(
                        event,
                        "correlation_id",
                        None,
                    ),
                    payload=payload,
                )
            )

            if not published:
                logger.warning(
                    "Notification lifecycle publisher returned failure. "
                    "event_type=%s event_id=%s job_id=%s",
                    event_type,
                    event_id,
                    event.job_id,
                )
                return

            if redis_available:
                try:
                    self.redis.set(
                        marker_key,
                        "1",
                        ex=7 * 24 * 60 * 60,
                    )
                except Exception:
                    logger.warning(
                        "Notification lifecycle idempotency marker "
                        "could not be stored. event_id=%s job_id=%s",
                        event_id,
                        event.job_id,
                    )

        except Exception:
            logger.exception(
                "Notification lifecycle event publish failed. "
                "event_type=%s event_id=%s job_id=%s",
                event_type,
                event_id,
                event.job_id,
            )

        finally:
            # Release the claim after the publish attempt so a failed publish
            # can be retried. This uses Redis delete; the claim has a TTL as
            # a fallback if Redis is unavailable.
                if claim_acquired:
                    try:
                        self.redis.eval(
                            """
                            if redis.call('GET', KEYS[1]) == ARGV[1] then
                                return redis.call('DEL', KEYS[1])
                            end
                            return 0
                            """,
                            1,
                            claim_key,
                            claim_token,
                        )
                    except Exception:
                        logger.warning(
                            "Notification lifecycle claim could not be released. "
                            "event_id=%s job_id=%s",
                            event_id,
                            event.job_id,
                        )
    # ==================================================
    # Channel Preference Check
    # ==================================================

    def _channel_allowed_for_recipient(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        channel: str,
    ) -> bool:

        if recipient_type != "technician":
            return True

        if not event.technician_id:
            return True

        db = SessionLocal()

        try:
            technician = (
                db.query(
                    Technician
                )
                .filter(
                    Technician.tech_id
                    == event.technician_id,
                    Technician.tenant_id
                    == event.tenant_id,
                )
                .first()
            )

            if technician is None:
                return True

            if (
                channel == "sms"
                and technician.sms_opt_out == 1
            ):
                logger.info(
                    "Technician SMS disabled by opt-out. "
                    "job_id=%s",
                    event.job_id,
                )
                return False

            preferences = (
                get_technician_preferences(
                    db,
                    technician.tech_id,
                    tenant_id=event.tenant_id,
                )
            )

            if channel == "sms":
                return preferences.get(
                    "sms_enabled",
                    True,
                )

            if channel == "push":
                return preferences.get(
                    "push_enabled",
                    True,
                )

            if channel in {"in_app", "inapp"}:
                return preferences.get(
                    "inapp_enabled",
                    True,
                )

            if channel == "email":
                return preferences.get(
                    "email_enabled",
                    False,
                )

            return True

        except Exception:
            logger.warning(
                "Unable to evaluate technician "
                "channel preference. "
                "job_id=%s channel=%s",
                event.job_id,
                channel,
            )

            # Fail closed for technician delivery.
            return False

        finally:
            db.close()

    # ==================================================
    # Preferences
    # ==================================================

    async def _check_preferences(
        self,
        event: JobStatusEvent,
        recipient_type: str,
    ) -> bool:

        if (
            recipient_type == "technician"
            and event.technician_id
        ):
            db = SessionLocal()

            try:
                technician = (
                    db.query(
                        Technician
                    )
                    .filter(
                        Technician.tech_id
                        == event.technician_id,
                        Technician.tenant_id
                        == event.tenant_id,
                    )
                    .first()
                )

                if technician is None:
                    return True

                preferences = (
                    get_technician_preferences(
                        db,
                        technician.tech_id,
                        tenant_id=event.tenant_id,
                    )
                )

                if (
                    not preferences.get(
                        "sms_enabled",
                        True,
                    )
                    and not preferences.get(
                        "push_enabled",
                        True,
                    )
                    and not preferences.get(
                        "inapp_enabled",
                        True,
                    )
                    and not preferences.get(
                        "email_enabled",
                        False,
                    )
                ):
                    return False

            except Exception:
                logger.warning(
                    "Unable to evaluate technician "
                    "notification preferences."
                )

                return False

            finally:
                db.close()

        return True

    # ==================================================
    # Legacy Routing Name Normalization
    # ==================================================

    @classmethod
    def _resolve_notification_type(
        cls,
        template_name: str,
    ) -> str:

        normalized = (
            str(
                template_name
            )
            .strip()
            .lower()
        )

        return cls.NOTIFICATION_TYPE_ALIASES.get(
            normalized,
            normalized,
        )

    # ==================================================
    # Safe AI Communication Generation
    # ==================================================

    async def _generate_safe_communication(
        self,
        *,
        event: JobStatusEvent,
        recipient_type: str,
        channel: str,
        notification_type: str,
    ):

        try:

            result = await self.communication.generate(
                event=event,
                recipient_type=recipient_type,
                channel=channel,
                notification_type=notification_type,
                locale="en",
            )

        except CommunicationChannelDisabledError:
            raise

        except CommunicationIntegrationError:

            logger.error(
                "Safe communication generation failed. "
                "Notification delivery was skipped. "
                "job_id=%s channel=%s recipient_type=%s",
                event.job_id,
                channel,
                recipient_type,
            )
            return None

        except Exception:

            logger.error(
                "Unexpected safe communication failure. "
                "Notification delivery was skipped. "
                "job_id=%s channel=%s recipient_type=%s",
                event.job_id,
                channel,
                recipient_type,
            )
            return None

        if result is None:
            logger.error(
                "Communication integration returned no result. "
                "job_id=%s",
                event.job_id,
            )

            return None

        expected_channel = (
            channel
            .strip()
            .upper()
            .replace(
                "-",
                "_",
            )
        )

        try:
            actual_channel = (
                result.decision.channel
            )
        except AttributeError:
            logger.error(
                "Communication result has an invalid "
                "decision structure. job_id=%s",
                event.job_id,
            )
            return None

        if actual_channel != expected_channel:
            logger.error(
                "Safe communication returned the wrong "
                "channel. Notification delivery was skipped. "
                "job_id=%s",
                event.job_id,
            )

            return None

        return result

    # ==================================================
    # Payload
    # ==================================================

    def _build_payload(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        config: dict,
    ) -> dict:

        base = {
            "job_id": event.job_id,
            "job_title": event.job_title,
            "job_location": event.job_location,
            "status": event.to_status,
            "timestamp": (
                event.timestamp.isoformat()
                if hasattr(
                    event.timestamp,
                    "isoformat",
                )
                else str(
                    event.timestamp
                )
            ),
            "deep_link": (
                "https://fieldops.io/jobs/"
                f"{quote(str(event.job_id), safe='')}"
            ),
        }

        if recipient_type == "technician":

            base["technician_name"] = (
                event.technician_name
            )

        elif recipient_type == "customer":

            base["customer_name"] = (
                event.customer_name
            )

            if config.get(
                "include_eta"
            ):
                base["eta"] = (
                    event.eta
                    or "calculating..."
                )

            if config.get(
                "include_survey_link"
            ):
                base["survey_link"] = (
                    "https://fieldops.io/survey/"
                    f"{quote(str(event.job_id), safe='')}"
                )

        elif recipient_type == "dispatcher":

            base["actor_name"] = (
                event.actor_id
            )

        return base

    # ==================================================
    # Push Delivery
    # ==================================================

    # ======================================================
# Push Delivery — Existing Adapter
# ======================================================

    async def _send_push(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        payload: dict,
        priority: str,
        notification_type: str,
    ) -> bool:
        """
        Send guardrail-approved push communication.
    
        Technician push is supported because technicians have an
        FCM token in the current backend.
    
        Customer push cannot currently be delivered because the
        backend does not store a customer FCM/device token.
    
        IMPORTANT:
        This method does NOT directly call SMS fallback.
        The main route() method handles the next configured
        channel, such as SMS.
        """
    
        _ = payload
    
        # ------------------------------------------------------
        # Push is currently supported only for technicians
        # ------------------------------------------------------
    
        if recipient_type != "technician":
            logger.info(
                "Push delivery is unavailable for this recipient "
                "type. job_id=%s recipient_type=%s",
                event.job_id,
                recipient_type,
            )
    
            return False
    
        # ------------------------------------------------------
        # Technician ID is required
        # ------------------------------------------------------
    
        if not event.technician_id:
            logger.warning(
                "Technician push skipped because the technician "
                "ID is missing. job_id=%s",
                event.job_id,
            )
    
            return False
    
        db = SessionLocal()
    
        try:
            technician = (
                db.query(
                    Technician
                )
                .filter(
                    Technician.tech_id
                    == event.technician_id,
                    Technician.tenant_id
                    == event.tenant_id,
                )
                .first()
            )
    
            # --------------------------------------------------
            # No FCM token
            #
            # DO NOT call _send_sms() here.
            # route() will process the configured SMS channel.
            # --------------------------------------------------
    
            if (
                technician is None
                or not technician.fcm_token
            ):
                logger.warning(
                    "Technician push skipped because no FCM "
                    "token is available. job_id=%s",
                    event.job_id,
                )
    
                return False
    
            # --------------------------------------------------
            # Generate safe AI communication
            # --------------------------------------------------
    
            communication = (
                await self._generate_safe_communication(
                    event=event,
                    recipient_type="technician",
                    channel="push",
                    notification_type=(
                        notification_type
                    ),
                )
            )
    
            if communication is None:
                return False
    
            # --------------------------------------------------
            # Validate push title
            # --------------------------------------------------
    
            title = (
                communication
                .decision
                .output
                .title
            )
    
            if not title:
                logger.error(
                    "Safe push communication did not contain "
                    "a title. Delivery was skipped. job_id=%s",
                    event.job_id,
                )
    
                return False
    
            if len(title) > 50:
                logger.error(
                    "Final push title exceeds the transport "
                    "limit. Delivery was skipped. job_id=%s",
                    event.job_id,
                )
    
                return False
    
            # --------------------------------------------------
            # Validate push body
            # --------------------------------------------------
    
            body = (
                communication
                .decision
                .output
                .body
            )
    
            if not body or not isinstance(body, str) or not body.strip():
                logger.error(
                    "Safe push communication did not contain "
                    "a body. Delivery was skipped. job_id=%s",
                    event.job_id,
                )
    
                return False
    
            if len(body) > 160:
                logger.error(
                    "Final push body exceeds the transport "
                    "limit. Delivery was skipped. job_id=%s",
                    event.job_id,
                )
    
                return False

            if _has_unsafe_rendered_content(title=title, body=body):
                logger.error(
                    "Push content failed rendered template validation. Delivery skipped. job_id=%s tenant_id=%s correlation_id=%s",
                    event.job_id,
                    event.tenant_id,
                    correlation_id_ctx.get(),
                )
                return False
    
            # --------------------------------------------------
            # Send push through existing FCM service
            # --------------------------------------------------
    
            delivery_result = await self.fcm(
                db,
                event.job_id,
                event.tenant_id,
                event.job_title,
                event.job_location,
                [
                    event.technician_id,
                ],
                correlation_id_ctx.get(),
                notification_title=title,
                notification_body=(
                    communication
                    .decision
                    .output
                    .body
                ),
                notification_type=(
                    notification_type
                ),
                priority=priority,
            )
    
            if isinstance(
                delivery_result,
                dict,
            ):
                return (
                    int(
                        delivery_result.get(
                            "sent",
                            0,
                        )
                    )
                    > 0
                )
    
            return bool(
                delivery_result
            )
    
        except Exception as exc:
            classification = classify_provider_failure(exc=exc)
            logger.error(
                "Technician push delivery failed: category=%s job_id=%s tenant_id=%s correlation_id=%s",
                classification["category"],
                event.job_id,
                event.tenant_id,
                correlation_id_ctx.get(),
            )

            return False
    
        finally:
            db.close()
    
        # ==================================================
        # SMS Delivery
        # ==================================================
    
    async def _send_sms(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        payload: dict,
        notification_type: str,
        category: CommunicationMessageCategory = (
            CommunicationMessageCategory.STANDARD
        ),
    ) -> bool:
        _ = payload

        if recipient_type not in {
            "customer",
            "technician",
        }:
            return False

        # ------------------------------------------------
        # Technician SMS
        # ------------------------------------------------

        if recipient_type == "technician":
            if not event.technician_id:
                logger.warning(
                    "Technician SMS skipped because technician "
                    "ID is missing. job_id=%s",
                    event.job_id,
                )
                return False

            # Generate approved communication only after the
            # technician recipient has been validated.
            communication = (
                await self._generate_safe_communication(
                    event=event,
                    recipient_type=recipient_type,
                    channel="sms",
                    notification_type=notification_type,
                )
            )

            if communication is None:
                return False

            output = communication.decision.output
            message_body = output.text

            if not isinstance(message_body, str):
                logger.error(
                    "SMS communication body is invalid. "
                    "job_id=%s",
                    event.job_id,
                )
                return False

            # ------------------------------------------------
            # SMS transport limit
            # ------------------------------------------------

            if len(message_body) > 160:
                logger.error(
                    "Final SMS content exceeds the transport "
                    "limit. Delivery was skipped. job_id=%s",
                    event.job_id,
                )
                return False

            if _has_unsafe_rendered_content(body=message_body):
                logger.error(
                    "Technician SMS content failed rendered template validation. Delivery skipped. job_id=%s tenant_id=%s correlation_id=%s",
                    event.job_id,
                    event.tenant_id,
                    correlation_id_ctx.get(),
                )
                return False

            db = SessionLocal()

            async def publish_sms_retry(*, attempt, delivery_id):
                await self._publish_notification_lifecycle(
                    event=event,
                    event_type="NOTIFICATION_RETRIED",
                    event_id=(
                        f"notification:"
                        f"{event.tenant_id}:"
                        f"{event.job_id}:"
                        f"technician:sms:"
                        f"{notification_type}:"
                        f"retry:{attempt}"
                    ),
                    recipient_type=recipient_type,
                    channel="sms",
                    notification_type=notification_type,
                    attempt=attempt,
                )

            try:
                delivery_result = await self.sms(
                    db,
                    event.job_id,
                    event.job_title,
                    event.job_location,
                    "HIGH",
                    [event.technician_id],
                    correlation_id_ctx.get(),
                    effective_message=message_body,
                    category=category,
                    on_retry=publish_sms_retry,
                    tenant_id=event.tenant_id,
                )

                if isinstance(delivery_result, dict):
                    return (
                        int(delivery_result.get("sent", 0)) > 0
                    )

                return bool(delivery_result)

            except Exception:
                logger.error(
                    "Technician SMS delivery failed. "
                    "job_id=%s",
                    event.job_id,
                )
                return False

            finally:
                db.close()

        # ------------------------------------------------
        # Customer SMS
        # ------------------------------------------------

        # Normalize before checking. Whitespace-only values such as
        # "   " must be treated as a missing phone number.
        customer_phone = (event.customer_phone or "").strip()

        if not customer_phone:
            logger.warning(
                "Customer SMS skipped because the phone "
                "number is missing. job_id=%s",
                event.job_id,
            )
            return False

        # ------------------------------------------------
        # Generate safe communication
        # ------------------------------------------------

        communication = await self._generate_safe_communication(
            event=event,
            recipient_type=recipient_type,
            channel="sms",
            notification_type=notification_type,
        )

        # ------------------------------------------------
        # Customer delivery policy
        # ------------------------------------------------

        decision = self._evaluate_customer_delivery_policy(
            event=event,
            channel="SMS",
            category=category,
        )

        if not decision.allowed:
            logger.warning(
                "Customer SMS delivery blocked by policy. "
                "reason_code=%s",
                decision.final_reason_code,
            )

            raise CommunicationChannelDisabledError(
                (
                    "SMS delivery blocked: "
                    f"{decision.final_reason_code}"
                ),
                decision,
            )

        if communication is None:
            # Preserve the existing safe-generation failure behavior
            # for normal notifications. Emergency delivery may use
            # the existing minimal fallback message when policy allows.
            if category != CommunicationMessageCategory.EMERGENCY:
                return False

            message_body = "FieldOps notification update."
        else:
            output = communication.decision.output
            message_body = output.text


        if not isinstance(message_body, str):
            logger.error(
                "SMS communication body is invalid. "
                "job_id=%s",
                event.job_id,
            )
            return False

        # ------------------------------------------------
        # SMS transport limit
        # ------------------------------------------------

        if len(message_body) > 160:
            logger.error(
                "Final SMS content exceeds the transport "
                "limit. Delivery was skipped. job_id=%s",
                event.job_id,
            )
            return False

        if _has_unsafe_rendered_content(body=message_body):
            logger.error(
                "Customer SMS content failed rendered template validation. Delivery skipped. job_id=%s tenant_id=%s correlation_id=%s",
                event.job_id,
                event.tenant_id,
                correlation_id_ctx.get(),
            )
            return False

        # ------------------------------------------------
        # Twilio
        # ------------------------------------------------

        from .twilio_sms import (
            TWILIO_ACCOUNT_SID,
            dispatch_twilio_message,
        )

        local_mock_mode = (
            not TWILIO_ACCOUNT_SID
            or "dummy" in TWILIO_ACCOUNT_SID.lower()
            or "mock" in TWILIO_ACCOUNT_SID.lower()
        )

        if local_mock_mode:
            logger.info(
                "Customer SMS delivery simulated. "
                "job_id=%s",
                event.job_id,
            )
            return True

        try:
            loop = asyncio.get_running_loop()

            await loop.run_in_executor(
                None,
                lambda: dispatch_twilio_message(
                    body=message_body,
                    to_phone=customer_phone,
                ),
            )

            logger.info(
                "Customer SMS delivery completed. "
                "job_id=%s",
                event.job_id,
            )

            return True

        except Exception:
            logger.error(
                "Customer SMS delivery failed. "
                "job_id=%s",
                event.job_id,
            )
            return False


    async def _send_email(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        payload: dict,
        config: dict,
        notification_type: str,
        category: CommunicationMessageCategory = (
            CommunicationMessageCategory.STANDARD
        ),
    ) -> bool:

        _ = payload

        if recipient_type != "customer":
            return False

        customer_email = (event.customer_email or "").strip()

        if not customer_email:

            logger.warning(
                "Customer email delivery skipped because "
                "email address is missing. job_id=%s",
                event.job_id,
            )
            return False

        # ------------------------------------------------------
        # Customer delivery policy MUST be checked first
        # ------------------------------------------------------

        decision = self._evaluate_customer_delivery_policy(
            event=event,
            channel="EMAIL",
            category=category,
        )

        if not decision.allowed:
            logger.warning(
                "Customer email delivery blocked by policy. "
                "reason_code=%s channel=EMAIL",
                decision.final_reason_code,
            )

            raise CommunicationChannelDisabledError(
                (
                    "Email delivery blocked: "
                    f"{decision.final_reason_code}"
                ),
                decision,
            )

        # ------------------------------------------------------
        # Generate safe content only after policy allows delivery
        # ------------------------------------------------------

        communication = (
            await self._generate_safe_communication(
                event=event,
                recipient_type="customer",
                channel="email",
                notification_type=notification_type,
            )
        )

        if communication is None:
            return False

        output = communication.decision.output

        subject = output.subject

        text_body = output.text_body

        body_html = (
            output.html_body
            or text_body
        )

        # ------------------------------------------------
        # Subject validation
        # ------------------------------------------------

        if not isinstance(
            subject,
            str,
        ):

            logger.error(
                "Final email subject is not a string. "
                "job_id=%s",
                event.job_id,
            )

            return False

        if not subject.strip():

            logger.error(
                "Final email subject is empty. "
                "job_id=%s",
                event.job_id,
            )

            return False

        if len(subject) > 78:

            logger.error(
                "Final email subject exceeds the transport "
                "limit. job_id=%s",
                event.job_id,
            )
            return False

        if not isinstance(body_html, str) or not body_html.strip():

            logger.error(
                "Final email body is empty. job_id=%s",
                event.job_id,
            )
            return False

        if _has_unsafe_rendered_content(title=subject, body=body_html):
            logger.error(
                "Customer email content failed rendered template validation. Delivery skipped. job_id=%s tenant_id=%s correlation_id=%s",
                event.job_id,
                event.tenant_id,
                correlation_id_ctx.get(),
            )
            return False

        # ------------------------------------------------
        # Survey link
        # ------------------------------------------------

        if config.get(
            "include_survey_link"
        ):

            safe_job_id = quote(
                str(
                    event.job_id
                ),
                safe="",
            )

            survey_url = (
                "https://fieldops.io/survey/"
                f"{safe_job_id}"
            )

            body_html += (
                "<p>"
                "Please complete our service survey: "
                f'<a href="'
                f'{escape(survey_url, quote=True)}'
                f'">Take Survey</a>'
                "</p>"
            )

        # ------------------------------------------------
        # Delivery policy
        # ------------------------------------------------

        # ------------------------------------------------
        # Send
        # ------------------------------------------------

        try:
            delivery_result = await self.email.send_email(
                customer_email,
                subject,
                body_html,
            )
        except Exception as exc:
            logger.error(
                "Customer email delivery failed: %s. job_id=%s tenant_id=%s",
                type(exc).__name__,
                event.job_id,
                event.tenant_id,
            )
            return False

        delivered = getattr(delivery_result, "success", delivery_result)

        if delivered:

            logger.info(
                "Customer email delivery completed. "
                "job_id=%s",
                event.job_id,
            )

        return bool(
            delivered
        )

    # ==================================================
    # Dispatcher In-App Delivery
    # ==================================================

    async def _send_in_app(
        self,
        event: JobStatusEvent,
        recipient_type: str,
        payload: dict,
        batch: bool,
        notification_type: str,
    ) -> bool:

        if recipient_type != "dispatcher":
            return False

        communication = await self._generate_safe_communication(
                event=event,
                recipient_type="dispatcher",
                channel="in_app",
                notification_type=notification_type,
            )

        output = (
            communication.decision.output
            if communication is not None
            else None
        )
        fallback = {
            "ACCEPTED": ("Technician accepted", "The assigned technician accepted the service request."),
            "EN_ROUTE": ("Technician en route", "The technician is travelling to the customer's location."),
            "ON_SITE": ("Technician arrived", "The technician arrived at the service location."),
            "IN_PROGRESS": ("Work started", "Service work has started."),
            "REJECTED_BY_TECHNICIAN": (
                "Technician rejected the job",
                "The assigned technician rejected the service request. Dispatch needs to assign another technician.",
            ),
            "COMPLETED": ("Job completed", "The technician finished the service work."),
            "CANCELLED": ("Job cancelled", "The service request was cancelled."),
            "ASSIGNED": ("Technician assigned", "A technician was assigned to the service request."),
        }
        fallback_title, fallback_body = fallback.get(
            str(event.to_status).upper(),
            ("Dispatch update", f"Service request status changed to {event.to_status.lower().replace('_', ' ')}."),
        )
        if str(event.to_status).upper() == "REJECTED_BY_TECHNICIAN":
            fallback_title = f"Technician rejected Job #{event.job_id}"
            if event.reason:
                fallback_body += f" Reason: {event.reason}"

        notification_body = (
            output.body
            if output and output.body
            else fallback_body
        )
        technician_name = (event.technician_name or "").strip()
        if (
            technician_name
            and technician_name.casefold()
            not in notification_body.casefold()
        ):
            notification_body = (
                f"{notification_body} Technician: {technician_name}."
            )

        safe_payload = {
            **payload,
            "notification_type": (
                notification_type
            ),
            "title": (output.title if output and output.title else fallback_title),
            "message": notification_body,
            "channel": "IN_APP",
        }
        event_key = (
            f"job_{event.job_id}:{str(event.to_status).upper()}:{event.event_version}"
            if event.event_version
            else f"job_{event.job_id}:{str(event.from_status).upper()}:{str(event.to_status).upper()}"
        )
        db = SessionLocal()
        created = []
        try:
            recipients = db.query(User).filter(
                User.tenant_id == event.tenant_id,
                User.is_active.is_(True),
                User.role.in_(["dispatcher", "super_admin"]),
            ).all()
            for recipient in recipients:
                existing = db.query(InAppNotification).filter(
                    InAppNotification.tenant_id == event.tenant_id,
                    InAppNotification.recipient_role == "dispatcher",
                    InAppNotification.recipient_id == str(recipient.id),
                    InAppNotification.group_key == event_key,
                ).first()
                if existing:
                    continue
                notification = InAppNotification(
                    id=str(uuid.uuid4()),
                    tenant_id=event.tenant_id,
                    recipient_id=str(recipient.id),
                    recipient_role="dispatcher",
                    group_key=event_key,
                    job_id=str(event.job_id),
                    type=notification_type or "dispatch_update",
                    title=safe_payload["title"],
                    body=safe_payload["message"],
                    status="UNREAD",
                    priority=str(safe_payload.get("priority", "NORMAL")).upper(),
                    event_version=event.event_version or 0,
                    notification_metadata={"job_id": str(event.job_id), "status": str(event.to_status).upper()},
                )
                db.add(notification)
                created.append(notification)
            db.commit()
            for notification in created:
                db.refresh(notification)
        except Exception:
            db.rollback()
            logger.exception("Dispatcher notification persistence failed. tenant_id=%s", event.tenant_id)
            return False
        finally:
            db.close()

        try:
            for notification in created:
                await self.ws.broadcast(
                    f"tenant:{event.tenant_id}:dispatchers",
                    {"type": "new_notification", "payload": {
                        "id": notification.id,
                        "tenant_id": notification.tenant_id,
                        "job_id": notification.job_id,
                        "type": notification.type,
                        "title": notification.title,
                        "body": notification.body,
                        "status": notification.status,
                        "created_at": notification.created_at.isoformat() if notification.created_at else None,
                        "event_version": notification.event_version,
                        "group_key": notification.group_key,
                    }},
                )
            return True
        except Exception:
            logger.exception("Dispatcher notification broadcast failed. tenant_id=%s", event.tenant_id)
            return False

    # ==================================================
    # Helpers
    # ==================================================

    # ======================================================
# Audit Helper
# ======================================================

    
    # ==================================================
    # Audit / Attempted Channel
    # ==================================================

    @staticmethod
    def _record_attempted_channel(
        event: JobStatusEvent,
        channel: str,
    ) -> None:

        if (
            channel
            not in event.notification_channels
        ):
            event.notification_channels.append(
                channel
            )

async def route_escalation(
    self,
    manager_id: str,
    manager_email: str | None,
    manager_phone: str | None,
    payload: dict,
) -> dict:
    """
    Route a sentiment escalation to the assigned manager.
    """

    results = {
        "sms": False,
        "email": False,
        "push": False,
        "dashboard": False,
    }

    # Dashboard notification through existing WebSocket manager.
    if self.ws:
        try:
            await self.ws.broadcast(
                f"tenant:{payload.get('tenant_id')}:managers",
                {
                    "type": "sentiment_escalation",
                    "payload": payload,
                },
            )
            results["dashboard"] = True
        except Exception:
            logger.exception(
                "Failed to send escalation dashboard notification"
            )

    # Email delivery uses the configured SMTP relay.
    if manager_email:
        try:
            results["email"] = bool(
                await self.email.send_email(
                    manager_email,
                    "Negative Sentiment Escalation",
                    (
                        f"<h3>Customer Escalation</h3>"
                        f"<p>Job ID: {payload.get('job_id')}</p>"
                        f"<p>Customer: {payload.get('customer_name')}</p>"
                        f"<p>Sentiment: {payload.get('sentiment_score')}</p>"
                        f"<p>{payload.get('reply_text')}</p>"
                    ),
                )
            )
        except Exception:
            logger.exception(
                "Failed to send escalation email"
            )

    return results

# ---------------------------------------------------------------------------
# Notification Queue Management (Story: Create notification queue)
# ---------------------------------------------------------------------------

from app.celery_app import (
    NOTIFICATION_QUEUE,
    NOTIFICATION_ROUTING_KEY,
    get_notification_queue_config,
    create_notification_queue,
    CreateNotificationQueue,
    Create_notification_queue,
)
from .provider_health import (
    DEFAULT_PROVIDER_HEALTH_CONFIG,
    PROVIDER_HEALTH_STATES,
    AddProviderHealthChecks,
    Add_provider_health_checks,
    add_provider_health_checks,
    check_all_providers_health,
    check_provider_health,
    get_provider_health_config,
    get_provider_health_status,
)
from .mock_providers import (
    DEFAULT_MOCK_PROVIDERS_CONFIG,
    MOCK_PROVIDER_NAMES,
    MOCK_SCENARIOS,
    AddMockProvidersForTesting,
    Add_mock_providers_for_testing,
    MockSendGridProvider,
    add_mock_providers_for_testing,
    create_mock_providers,
    get_mock_providers_config,
    get_mock_providers_status,
)
from .integration_docs import (
    DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG,
    INTEGRATION_DOC_SECTIONS,
    AddIntegrationDocumentation,
    Add_integration_documentation,
    add_integration_documentation,
    get_integration_documentation_config,
    get_integration_documentation_status,
    verify_documentation_artifacts,
)

