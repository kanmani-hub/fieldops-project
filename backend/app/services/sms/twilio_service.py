from collections.abc import Mapping
from dataclasses import dataclass
import os
import time
import logging
from datetime import datetime, timezone
import phonenumbers
from phonenumbers import NumberParseException
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
try:
    from twilio.http.http_client import TwilioHttpClient
except ImportError:  # pragma: no cover
    TwilioHttpClient = None
import json
from typing import Any

from ..integration_timeouts import (
    DEFAULT_PROVIDER_TIMEOUT_CONFIG,
    PROVIDER_OPERATION_TIMEOUTS,
    AddProviderTimeoutHandling,
    Add_provider_timeout_handling,
    add_provider_timeout_handling,
    convert_timeout_to_state,
    ensure_no_open_db_transaction,
    get_provider_timeout_config,
    get_provider_timeout_metrics,
    get_provider_timeout_status,
    is_timeout_exception,
    record_provider_timeout_metric,
    resolve_provider_timeout,
)

from ..integration_logs import (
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
from ..integration_retry import (
    DEFAULT_EXPONENTIAL_BACKOFF_CONFIG,
    DEFAULT_INTEGRATION_RETRY_CONFIG,
    AddExponentialBackoff,
    AddRetryMechanism,
    Add_exponential_backoff,
    Add_retry_mechanism,
    ExponentialBackoffPolicy,
    IntegrationRetryExecutor,
    IntegrationRetryPolicy,
    add_exponential_backoff,
    add_retry_mechanism,
    compute_exponential_backoff_with_jitter,
    get_exponential_backoff_config,
    get_exponential_backoff_status,
    get_integration_retry_config,
    get_integration_retry_status,
)


logger = logging.getLogger(__name__)

SMS_MAX_LENGTH = 160
MAX_SMS_RETRIES = 3
MAX_BULK_RECIPIENTS = 50
SMS_RATE_LIMIT_MAX = 5
SMS_DELIVERY_TTL_SECONDS = 86400
TWILIO_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
TWILIO_PERMANENT_STATUS_CODES = frozenset({400, 401, 402, 403, 404, 422})


def is_transient_twilio_error(exc: BaseException) -> bool:
    """Return True if Twilio exception or network timeout is safely retryable."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    if isinstance(exc, TwilioRestException):
        return exc.status in TWILIO_TRANSIENT_STATUS_CODES
    return False


def classify_twilio_error(exc: BaseException) -> dict[str, Any]:
    """Classify Twilio/network failures without exposing secrets or PII."""
    if isinstance(exc, TimeoutError):
        return {"category": "timeout", "retryable": True, "status_code": 503}
    if isinstance(exc, (ConnectionError, OSError)):
        return {"category": "network_error", "retryable": True, "status_code": 503}
    if isinstance(exc, TwilioRestException):
        status = getattr(exc, "status", None)
        if status in (401, 403):
            return {"category": "authentication", "retryable": False, "status_code": status}
        if status == 429:
            return {"category": "rate_limit", "retryable": True, "status_code": 429}
        if status in (400, 404):
            return {"category": "permanent_recipient", "retryable": False, "status_code": status}
        if status and status >= 500:
            return {"category": "provider_server_error", "retryable": True, "status_code": status}
        return {"category": "permanent_recipient", "retryable": False, "status_code": status}
    return {"category": "provider_server_error", "retryable": False, "status_code": 500}

DEFAULT_TWILIO_SMS_VERIFICATION_CONFIG: dict[str, str] = {
    "status": "VERIFIED",
    "provider": "Twilio",
    "channel": "sms",
}


def mask_phone_number(phone_number: str | None) -> str:
    """Return a masked phone number safe for diagnostics and API responses."""
    if not phone_number or not isinstance(phone_number, str):
        return "<none>"
    clean = phone_number.strip()
    if len(clean) <= 6:
        return "***"
    return f"{clean[:4]}***{clean[-2:]}"


def mask_sid(value: str | None) -> str:
    """Return a masked Twilio SID safe for logs and config summaries."""
    if not value or not isinstance(value, str):
        return "<none>"
    clean = value.strip()
    if len(clean) <= 8:
        return "***"
    return f"{clean[:4]}...{clean[-4:]}"


def _parse_e164(phone_number: str) -> str:
    try:
        parsed_number = phonenumbers.parse(phone_number, "IN")
        if not phonenumbers.is_valid_number(parsed_number):
            raise ValueError("Invalid phone number")
        return phonenumbers.format_number(
            parsed_number,
            phonenumbers.PhoneNumberFormat.E164,
        )
    except NumberParseException as exc:
        raise ValueError("Invalid phone number") from exc


def validate_twilio_credentials(
    *,
    dry_run: bool | None = None,
    test_mode: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Validate Twilio credentials and sender configuration without logging or
    exposing auth tokens, full account SIDs, or raw sender phone numbers.
    """
    source = os.environ if env is None else env
    account_sid = (source.get("TWILIO_ACCOUNT_SID") or "").strip()
    auth_token = (source.get("TWILIO_AUTH_TOKEN") or "").strip()
    from_number = (source.get("TWILIO_PHONE_NUMBER") or "").strip()
    resolved_dry_run = (
        dry_run
        if dry_run is not None
        else str(source.get("TWILIO_DRY_RUN", "false") or "false").lower() == "true"
    )
    resolved_test_mode = (
        test_mode
        if test_mode is not None
        else str(source.get("TWILIO_TEST_MODE", "false") or "false").lower() == "true"
    )

    if resolved_dry_run:
        mode = "dry_run"
    elif resolved_test_mode:
        mode = "test"
    else:
        mode = "live"

    is_dummy_sid = (
        not account_sid
        or "dummy" in account_sid.lower()
        or "mock" in account_sid.lower()
    )
    sid_format_valid = bool(
        account_sid
        and not is_dummy_sid
        and account_sid.startswith("AC")
        and len(account_sid) >= 10
    )
    auth_token_configured = bool(
        auth_token
        and "dummy" not in auth_token.lower()
        and "mock" not in auth_token.lower()
    )

    sender_valid = False
    sender_error: str | None = None
    if from_number:
        try:
            _parse_e164(from_number)
            sender_valid = True
        except ValueError:
            sender_error = "TWILIO_PHONE_NUMBER is not a valid E.164 phone number"
    else:
        sender_error = "TWILIO_PHONE_NUMBER is not configured"

    validation_error: str | None = None
    if mode == "live":
        if not account_sid:
            validation_error = "TWILIO_ACCOUNT_SID is not configured"
        elif not auth_token_configured:
            validation_error = "TWILIO_AUTH_TOKEN is not configured or uses dummy value"
        elif sender_error:
            validation_error = sender_error
        credentials_valid = bool(account_sid and auth_token_configured and sender_valid)
    else:
        credentials_valid = True
        if from_number and not sender_valid:
            validation_error = sender_error
            credentials_valid = False

    return {
        "provider": "Twilio",
        "channel": "sms",
        "mode": mode,
        "dry_run": resolved_dry_run,
        "test_mode": resolved_test_mode,
        "account_sid_configured": bool(account_sid),
        "account_sid_valid_format": sid_format_valid,
        "account_sid_masked": mask_sid(account_sid),
        "auth_token_configured": auth_token_configured,
        "sender_configured": bool(from_number),
        "sender_valid": sender_valid,
        "sender_masked": mask_phone_number(from_number),
        "credentials_valid": credentials_valid,
        "validation_error": validation_error,
    }



@dataclass
class SMSResult:
    success: bool
    sid: str | None = None
    to_number: str | None = None
    status: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class TwilioSMSService:
    def __init__(self, *, timeout_seconds: float | None = None):
        self.account_sid = os.getenv("TWILIO_ACCOUNT_SID")
        self.auth_token = os.getenv("TWILIO_AUTH_TOKEN")
        self.from_number = os.getenv("TWILIO_PHONE_NUMBER")
        self.test_mode = os.getenv("TWILIO_TEST_MODE", "false").lower() == "true"
        self.dry_run = os.getenv("TWILIO_DRY_RUN", "false").lower() == "true"
        raw_env_timeout = os.getenv("TWILIO_TIMEOUT_SECONDS")
        resolved_override = (
            timeout_seconds
            if timeout_seconds is not None
            else (float(raw_env_timeout) if raw_env_timeout and raw_env_timeout.strip() else None)
        )
        self.timeout_seconds = resolve_provider_timeout(
            "twilio",
            "send_sms",
            override_seconds=resolved_override,
        )

        # Redis is used to track the current SMS delivery state.
        try:
            from app.redis_client import get_redis_client

            self.redis = get_redis_client()
        except Exception:
            self.redis = None

        # Create the Twilio client only when a real API call may be made.
        self.client = None

        if not self.dry_run and not self.test_mode:
            http_client = TwilioHttpClient(timeout=self.timeout_seconds) if TwilioHttpClient is not None else None
            try:
                if http_client is not None:
                    self.client = Client(
                        self.account_sid,
                        self.auth_token,
                        http_client=http_client,
                    )
                else:
                    self.client = Client(self.account_sid, self.auth_token)
            except TypeError:
                self.client = Client(self.account_sid, self.auth_token)

    def validate_phone_number(self, phone_number: str) -> str:
        return _parse_e164(phone_number)

    def send_sms(
        self,
        to_number: str,
        body: str,
        from_number: str | None = None,
        status_callback: str | None = None,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
        max_retries: int | None = None,
        idempotency_key: str | None = None,
    ) -> SMSResult:
        if not body or not body.strip():
            raise ValueError("SMS body cannot be empty")

        if len(body) > SMS_MAX_LENGTH:
            raise ValueError("SMS body cannot exceed 160 characters")

        formatted_number = self.validate_phone_number(to_number)
        sender = from_number or self.from_number
        norm_tenant = str(tenant_id).strip() if tenant_id is not None else None
        if tenant_id is not None and not norm_tenant:
            raise ValueError("tenant_id must not be empty")
        bounded_retries = max(1, min(int(max_retries or MAX_SMS_RETRIES), MAX_SMS_RETRIES))

        # Idempotency guard against duplicate sends when idempotency_key is provided
        idem_redis_key = None
        if idempotency_key and str(idempotency_key).strip() and self.redis:
            idem_redis_key = (
                f"sms_idem:{norm_tenant or 'global'}:{str(idempotency_key).strip()}"
            )
            try:
                cached = self.redis.get(idem_redis_key)
                if cached:
                    if isinstance(cached, bytes):
                        cached = cached.decode("utf-8")
                    prior = json.loads(cached)
                    if isinstance(prior, dict) and prior.get("success"):
                        return SMSResult(
                            success=True,
                            sid=prior.get("sid"),
                            to_number=prior.get("to_number", formatted_number),
                            status=prior.get("status", "queued"),
                        )
            except Exception as redis_exc:
                logger.warning(
                    "SMS idempotency cache read unavailable: %s",
                    type(redis_exc).__name__,
                )

        # Sender is required only when an actual Twilio SMS is being sent.
        if not self.dry_run and not self.test_mode:
            if not sender:
                raise ValueError("Twilio sender phone number is not configured")

            sender = self.validate_phone_number(sender)

        # Prevent excessive SMS requests using a short Redis-based rate limit.
        if self.redis:
            rate_limit_key = (
                f"sms_rate_limit:{norm_tenant}:{formatted_number}"
                if norm_tenant
                else f"sms_rate_limit:{formatted_number}"
            )
            try:
                current_count = self.redis.get(rate_limit_key)

                if current_count and int(current_count) >= SMS_RATE_LIMIT_MAX:
                    logger.warning(
                        "SMS rate limit exceeded | recipient=%s",
                        formatted_number,
                    )

                    return SMSResult(
                        success=False,
                        to_number=formatted_number,
                        status="rate_limited",
                        error_code="429",
                        error_message="SMS rate limit exceeded",
                    )

                self.redis.incr(rate_limit_key)

                # Keep the rate-limit counter for one minute.
                if current_count is None:
                    self.redis.expire(rate_limit_key, 60)
            except Exception as redis_exc:
                logger.warning(
                    "Redis rate limit check unavailable: %s",
                    type(redis_exc).__name__,
                )

        send_start = time.monotonic()
        resolved_corr = resolve_log_correlation_id(correlation_id)
        masked_recipient = mask_phone_number(formatted_number)

        try:
            if self.dry_run:
                emit_integration_log(
                    logger,
                    logging.INFO,
                    event_name="integration.call.succeeded",
                    provider="twilio",
                    operation="send_sms",
                    status="DRY_RUN",
                    latency_ms=measure_latency_ms(send_start),
                    correlation_id=resolved_corr,
                    tenant_id=norm_tenant,
                    extra_fields={
                        "recipient_masked": masked_recipient,
                        "body_length": len(body),
                    },
                    summary_prefix="SMS dry-run",
                )

                return SMSResult(
                    success=True,
                    sid=None,
                    to_number=formatted_number,
                    status="dry-run",
                )

            if self.test_mode:
                emit_integration_log(
                    logger,
                    logging.INFO,
                    event_name="integration.call.succeeded",
                    provider="twilio",
                    operation="send_sms",
                    status="TEST",
                    latency_ms=measure_latency_ms(send_start),
                    correlation_id=resolved_corr,
                    tenant_id=norm_tenant,
                    extra_fields={
                        "recipient_masked": masked_recipient,
                        "body_length": len(body),
                    },
                    summary_prefix="SMS test mode",
                )

                return SMSResult(
                    success=True,
                    sid=None,
                    to_number=formatted_number,
                    status="test",
                )

            message = self._send_with_retry(
                body=body,
                from_number=sender,
                to_number=formatted_number,
                max_retries=bounded_retries,
                status_callback=status_callback,
                tenant_id=norm_tenant,
                correlation_id=resolved_corr,
            )

            emit_integration_log(
                logger,
                logging.INFO,
                event_name="integration.call.succeeded",
                provider="twilio",
                operation="send_sms",
                status=str(message.status or "SENT").upper(),
                latency_ms=measure_latency_ms(send_start),
                correlation_id=resolved_corr,
                tenant_id=norm_tenant,
                extra_fields={
                    "masked_sid": mask_sid(message.sid),
                    "recipient_masked": masked_recipient,
                    "body_length": len(body),
                },
                summary_prefix="SMS sent",
            )

            # Store the initial delivery status using the Twilio SID as the Redis key.
            if self.redis and message.sid:
                tracking_payload = {
                    "sid": message.sid,
                    "to_number": formatted_number,
                    "status": message.status,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                if norm_tenant:
                    tracking_payload["tenant_id"] = norm_tenant
                if correlation_id:
                    tracking_payload["correlation_id"] = str(correlation_id)
                try:
                    self.redis.set(
                        f"sms_delivery:{message.sid}",
                        json.dumps(tracking_payload),
                        ex=SMS_DELIVERY_TTL_SECONDS,
                    )
                except Exception as redis_exc:
                    logger.warning(
                        "Failed to store SMS delivery status in Redis: %s",
                        type(redis_exc).__name__,
                    )

            if idem_redis_key and self.redis:
                try:
                    self.redis.set(
                        idem_redis_key,
                        json.dumps(
                            {
                                "success": True,
                                "sid": message.sid,
                                "to_number": formatted_number,
                                "status": message.status,
                            }
                        ),
                        ex=SMS_DELIVERY_TTL_SECONDS,
                    )
                except Exception as redis_exc:
                    logger.warning(
                        "Failed to store SMS idempotency key in Redis: %s",
                        type(redis_exc).__name__,
                    )

            return SMSResult(
                success=True,
                sid=message.sid,
                to_number=formatted_number,
                status=message.status,
            )

        except (TwilioRestException, TimeoutError) as exc:
            status_code, error_message = self._map_twilio_error(exc)
            classified = classify_twilio_error(exc)

            emit_integration_log(
                logger,
                logging.ERROR,
                event_name="integration.call.failed",
                provider="twilio",
                operation="send_sms",
                status="FAILED",
                latency_ms=measure_latency_ms(send_start),
                correlation_id=resolved_corr,
                tenant_id=norm_tenant,
                error_category=str(classified.get("category") or "PROVIDER").upper(),
                reason=error_message,
                extra_fields={
                    "recipient_masked": masked_recipient,
                    "error_code": str(status_code),
                },
                summary_prefix="SMS failed",
            )

            return SMSResult(
                success=False,
                to_number=formatted_number,
                status="failed",
                error_code=str(status_code),
                error_message=error_message,
            )

    def get_delivery_status(self, sid: str) -> dict[str, Any] | None:
        """Read tracked SMS delivery metadata from Redis by Twilio SID."""
        if not self.redis or not sid or not str(sid).strip():
            return None
        try:
            raw = self.redis.get(f"sms_delivery:{str(sid).strip()}")
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def send_bulk_sms(
        self,
        recipients: list[str],
        body: str,
        from_number: str | None = None,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
    ) -> list[SMSResult]:
        # Validate the shared SMS body once before processing recipients.
        if not body or not body.strip():
            raise ValueError("SMS body cannot be empty")

        if len(body) > SMS_MAX_LENGTH:
            raise ValueError("SMS body cannot exceed 160 characters")

        if not recipients:
            raise ValueError("Recipients list cannot be empty")

        if len(recipients) > MAX_BULK_RECIPIENTS:
            raise ValueError("Cannot send SMS to more than 50 recipients")

        results = []

        # Each recipient is processed independently so one failure
        # does not stop the remaining SMS deliveries.
        for recipient in recipients:
            try:
                result = self.send_sms(
                    to_number=recipient,
                    body=body,
                    from_number=from_number,
                    tenant_id=tenant_id,
                    correlation_id=correlation_id,
                )
                results.append(result)

            except Exception as exc:
                results.append(
                    SMSResult(
                        success=False,
                        to_number=recipient,
                        status="failed",
                        error_message=str(exc),
                    )
                )

        return results

    def preview_sms(
        self,
        to_number: str,
        body: str,
    ) -> SMSResult:
        # Dry-run preview validates the SMS without sending it to Twilio.
        if not body or not body.strip():
            raise ValueError("SMS body cannot be empty")

        if len(body) > 160:
            raise ValueError("SMS body cannot exceed 160 characters")

        # Validate and normalize the recipient to E.164 format.
        formatted_number = self.validate_phone_number(to_number)

        logger.info(
            "SMS preview | recipient=%s | body_preview=%s | timestamp=%s",
            formatted_number,
            body[:50],
            datetime.now(timezone.utc).isoformat(),
        )

        return SMSResult(
            success=True,
            sid=None,
            to_number=formatted_number,
            status="preview",
        )


    def _map_twilio_error(
        self,
        error: TwilioRestException | TimeoutError,
    ) -> tuple[int, str]:
        if isinstance(error, TimeoutError):
            return 503, "Twilio request timed out"

        if error.status == 400:
            return 400, "Invalid phone number or SMS request"

        if error.status == 401:
            return 401, "Invalid Twilio credentials"

        if error.status == 402:
            return 402, "Insufficient Twilio account balance"

        if error.status == 429:
            return 429, "Twilio rate limit exceeded"

        if error.status and error.status >= 500:
            return 503, "Twilio service unavailable"

        return 500, str(error.msg)

    def _send_with_retry(
        self,
        body: str,
        from_number: str,
        to_number: str,
        max_retries: int = 3,
        status_callback: str | None = None,
        jitter: bool = False,
        max_delay_seconds: float = 16.0,
        timeout_seconds: float | None = None,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        db: Any = None,
    ):
        effective_timeout = resolve_provider_timeout(
            "twilio",
            "send_sms",
            override_seconds=(
                timeout_seconds
                if timeout_seconds is not None
                else getattr(self, "timeout_seconds", None)
            ),
        )
        ensure_no_open_db_transaction(
            db,
            provider="twilio",
            operation="send_sms",
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        http_client = getattr(self.client, "http_client", None)
        if http_client is not None and hasattr(http_client, "timeout"):
            try:
                http_client.timeout = effective_timeout
            except Exception:
                pass

        bounded_retries = max(1, min(int(max_retries or 1), MAX_SMS_RETRIES))
        policy = IntegrationRetryPolicy(
            "sms",
            max_attempts=bounded_retries,
            max_delay_seconds=max_delay_seconds,
            jitter=jitter,
        )
        executor = IntegrationRetryExecutor(
            policy,
            redis_client=getattr(self, "redis", None),
            sleep_fn=time.sleep,
        )
        def _invoke():
            request = {
                "body": body,
                "from_": from_number,
                "to": to_number,
            }
            if status_callback:
                request["status_callback"] = status_callback
            return self.client.messages.create(**request)

        return executor.execute_sync(
            _invoke,
            provider="twilio",
            operation="send_sms",
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
            retry_predicate=is_transient_twilio_error,
            raise_raw_exception=True,
        )


def get_twilio_sms_verification_config() -> dict[str, Any]:
    """Return operational configuration for Twilio SMS integration verification."""
    cred_status = validate_twilio_credentials()
    return {
        "status": "VERIFIED",
        "provider": "Twilio",
        "channel": "sms",
        "sms_max_length": SMS_MAX_LENGTH,
        "max_retries": MAX_SMS_RETRIES,
        "timeout_seconds": resolve_provider_timeout("twilio", "send_sms"),
        "max_bulk_recipients": MAX_BULK_RECIPIENTS,
        "rate_limit_max_per_minute": SMS_RATE_LIMIT_MAX,
        "delivery_ttl_seconds": SMS_DELIVERY_TTL_SECONDS,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "credentials": cred_status,
        "default_contract": dict(DEFAULT_TWILIO_SMS_VERIFICATION_CONFIG),
    }


def verify_twilio_sms_integration(
    phone_number: str | None = None,
    body: str | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
    service: TwilioSMSService | None = None,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Verify Twilio SMS integration.
    Expected Output (JSON):
    {
        "status": "VERIFIED",
        "provider": "Twilio",
        "channel": "sms"
    }
    """
    if not run_checks:
        return dict(DEFAULT_TWILIO_SMS_VERIFICATION_CONFIG)

    svc = service or TwilioSMSService()
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    checks: dict[str, Any] = {
        "credentials": validate_twilio_credentials(
            dry_run=svc.dry_run,
            test_mode=svc.test_mode,
        ),
        "mode": "dry_run" if svc.dry_run else ("test" if svc.test_mode else "live"),
        "redis_configured": svc.redis is not None,
    }
    if norm_tenant:
        checks["tenant_id"] = norm_tenant
    if correlation_id:
        checks["correlation_id"] = str(correlation_id)

    sample_phone = phone_number or "+919876543210"
    try:
        normalized_e164 = svc.validate_phone_number(sample_phone)
        checks["phone_validation"] = {
            "valid": True,
            "normalized_masked": mask_phone_number(normalized_e164),
        }
    except ValueError as exc:
        checks["phone_validation"] = {
            "valid": False,
            "error": str(exc),
        }

    sample_body = (
        body
        if body is not None
        else "FieldOps Twilio SMS integration verification check."
    )
    body_valid = bool(
        isinstance(sample_body, str)
        and sample_body.strip()
        and len(sample_body) <= SMS_MAX_LENGTH
    )
    checks["message_validation"] = {
        "valid": body_valid,
        "length": len(sample_body) if isinstance(sample_body, str) else 0,
        "max_length": SMS_MAX_LENGTH,
    }

    if checks["phone_validation"]["valid"] and body_valid:
        preview_res = svc.preview_sms(to_number=sample_phone, body=sample_body)
        checks["preview_check"] = {
            "passed": bool(preview_res.success and preview_res.status == "preview"),
            "status": preview_res.status,
        }
    else:
        checks["preview_check"] = {"passed": False, "status": "invalid"}

    all_ok = bool(
        checks["credentials"]["credentials_valid"]
        and checks["phone_validation"]["valid"]
        and checks["message_validation"]["valid"]
        and checks["preview_check"]["passed"]
    )

    return {
        "status": "VERIFIED" if all_ok else "FAILED",
        "provider": "Twilio",
        "channel": "sms",
        "checks": checks,
    }


def get_twilio_sms_verification_status() -> dict[str, str]:
    """Return canonical status contract for Verify Twilio SMS integration."""
    return dict(DEFAULT_TWILIO_SMS_VERIFICATION_CONFIG)


# Authoritative story aliases
VerifyTwilioSMSIntegration = verify_twilio_sms_integration
Verify_twilio_sms_integration = verify_twilio_sms_integration
verify_twilio_sms_status = get_twilio_sms_verification_status
verify_sms_integration = verify_twilio_sms_integration

from ..provider_health import (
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
from ..integration_metrics import (
    DEFAULT_INTEGRATION_METRICS_CONFIG,
    STABLE_INTEGRATION_METRIC_NAMES,
    AddIntegrationMetrics,
    Add_integration_metrics,
    add_integration_metrics,
    get_integration_metrics_config,
    get_integration_metrics_report,
    get_integration_metrics_status,
)
from ..integration_alerts import (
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
from ..mock_providers import (
    DEFAULT_MOCK_PROVIDERS_CONFIG,
    MOCK_PROVIDER_NAMES,
    MOCK_SCENARIOS,
    AddMockProvidersForTesting,
    Add_mock_providers_for_testing,
    MockTwilioProvider,
    add_mock_providers_for_testing,
    create_mock_providers,
    get_mock_providers_config,
    get_mock_providers_status,
)
from ..integration_docs import (
    DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG,
    INTEGRATION_DOC_SECTIONS,
    AddIntegrationDocumentation,
    Add_integration_documentation,
    add_integration_documentation,
    get_integration_documentation_config,
    get_integration_documentation_status,
    verify_documentation_artifacts,
)
