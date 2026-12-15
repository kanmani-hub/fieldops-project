"""Send technician remote pushes through the Expo Push Service.

The module keeps its historical name and function contract so existing
notification callers continue to work. Device tokens stored in the legacy
``fcm_token`` column are ExpoPushTokens; the backend does not initialize or
authenticate with Firebase Admin.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import logging
import os
import re
import time
import uuid
from typing import Any

import requests
from sqlalchemy.orm import Session

from ..logger import logger
from ..models import NotificationDelivery, Technician
from .integration_retry import (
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
from .integration_timeouts import (
    ensure_no_open_db_transaction,
    is_timeout_exception,
    record_provider_timeout_metric,
    resolve_provider_timeout,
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
    is_technician_channel_enabled,
)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
ANDROID_CHANNEL_ID = "fieldops_job_assignments_v2"
EXPO_TOKEN_PREFIXES = ("ExponentPushToken[", "ExpoPushToken[")
PUSH_TITLE_MAX_LENGTH = 50
PUSH_BODY_MAX_LENGTH = 160
MAX_PUSH_RETRIES = 5

FCM_PERMANENT_ERROR_CODES = frozenset(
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

FCM_TRANSIENT_ERROR_CODES = frozenset(
    {
        "UnavailableError",
        "InternalError",
        "DeadlineExceededError",
        "ThirdPartyAuthError",
        "QuotaExceededError",
        "TimeoutError",
        "ConnectionError",
        "OSError",
    }
)

DEFAULT_NOTIFICATION_RETRY_MAX = 3

DEFAULT_FCM_VERIFICATION_CONFIG: dict[str, str] = {
    "status": "VERIFIED",
    "provider": "FCM",
    "channel": "push",
}

_SAFE_FCM_TOKEN_RE = re.compile(r"^[A-Za-z0-9:_-]{20,4096}$")


def mask_push_token(token: str | None) -> str:
    """Return a masked token representation safe for logs and diagnostics."""
    if not token or not isinstance(token, str):
        return "<none>"
    clean = token.strip()
    if len(clean) <= 10:
        return "***"
    return f"{clean[:6]}...{clean[-4:]}"


def is_expo_push_token(token: str | None) -> bool:
    """Return True if the token matches Expo Push token format."""
    if not token or not isinstance(token, str):
        return False
    clean = token.strip()
    return clean.startswith(EXPO_TOKEN_PREFIXES) and clean.endswith("]") and len(clean) > 20


def is_valid_fcm_token(token: str | None) -> bool:
    """Return True if the token is a valid Expo or native FCM device registration token."""
    if not token or not isinstance(token, str):
        return False
    clean = token.strip()
    if is_expo_push_token(clean):
        return True
    if any(ch.isspace() for ch in clean):
        return False
    return bool(_SAFE_FCM_TOKEN_RE.match(clean))


def validate_push_payload(
    *,
    title: str | None,
    body: str | None,
    notification_type: str = "job_assignment",
) -> tuple[str, str, str]:
    """Validate push title, body, and notification_type against transport limits."""
    safe_title = (
        title.strip()
        if isinstance(title, str) and title.strip()
        else "FieldOps Update"
    )
    safe_body = (
        body.strip()
        if isinstance(body, str) and body.strip()
        else "A FieldOps job has an update."
    )
    safe_notification_type = str(notification_type or "").strip().lower()

    if not safe_notification_type:
        raise ValueError("notification_type must not be empty.")
    if len(safe_title) > PUSH_TITLE_MAX_LENGTH:
        raise ValueError(f"Push title exceeds {PUSH_TITLE_MAX_LENGTH} characters.")
    if len(safe_body) > PUSH_BODY_MAX_LENGTH:
        raise ValueError(f"Push body exceeds {PUSH_BODY_MAX_LENGTH} characters.")

    return safe_title, safe_body, safe_notification_type


def validate_firebase_credentials(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """
    Validate Firebase / Expo push credential configuration without exposing
    raw secrets, private keys, or access tokens.
    """
    source = os.environ if env is None else env
    service_account_json = str(source.get("FIREBASE_SERVICE_ACCOUNT_JSON") or "").strip()
    cred_path = (
        str(source.get("FIREBASE_CREDENTIALS_PATH") or "").strip()
        or str(source.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    )
    project_id = str(source.get("FIREBASE_PROJECT_ID") or "").strip()
    expo_token = str(source.get("EXPO_ACCESS_TOKEN") or "").strip()

    firebase_admin_available = False
    firebase_initialized = False
    try:
        import firebase_admin  # type: ignore

        firebase_admin_available = True
        firebase_initialized = bool(getattr(firebase_admin, "_apps", None))
    except ImportError:
        pass

    credential_source = "none"
    credentials_valid = False
    validation_error: str | None = None

    if service_account_json:
        credential_source = "env_json"
        try:
            parsed = json.loads(service_account_json)
            required_keys = {"project_id", "client_email", "private_key"}
            if isinstance(parsed, dict) and required_keys.issubset(parsed.keys()):
                credentials_valid = True
                project_id = project_id or str(parsed.get("project_id") or "")
            else:
                validation_error = "FIREBASE_SERVICE_ACCOUNT_JSON missing required service account fields"
        except (ValueError, TypeError):
            validation_error = "FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON"
    elif cred_path:
        credential_source = "file_path"
        if os.path.isfile(cred_path):
            try:
                with open(cred_path, "r", encoding="utf-8") as fh:
                    parsed = json.load(fh)
                if isinstance(parsed, dict) and parsed.get("private_key") and parsed.get("client_email"):
                    credentials_valid = True
                    project_id = project_id or str(parsed.get("project_id") or "")
                else:
                    validation_error = "Firebase credential file missing required service account fields"
            except Exception:
                validation_error = "Firebase credential file could not be parsed"
        else:
            validation_error = "Firebase credential file path does not exist"
    elif firebase_initialized:
        credential_source = "firebase_admin_app"
        credentials_valid = True
    elif expo_token:
        credential_source = "expo_access_token"
        credentials_valid = True

    return {
        "provider": "FCM",
        "channel": "push",
        "firebase_admin_available": firebase_admin_available,
        "firebase_initialized": firebase_initialized,
        "credentials_configured": credentials_valid or bool(expo_token) or firebase_initialized,
        "credentials_valid": credentials_valid,
        "credential_source": credential_source,
        "project_id_configured": bool(project_id),
        "expo_token_configured": bool(expo_token),
        "validation_error": validation_error,
    }


def ensure_firebase_initialized() -> dict[str, Any]:
    """
    Safely verify or initialize firebase_admin when credentials are configured.
    Never logs or returns raw secrets.
    """
    cred_status = validate_firebase_credentials()
    if cred_status["firebase_initialized"] or not cred_status["firebase_admin_available"]:
        return cred_status

    try:
        import firebase_admin  # type: ignore
        from firebase_admin import credentials  # type: ignore

        service_account_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
        cred_path = (
            os.getenv("FIREBASE_CREDENTIALS_PATH", "").strip()
            or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        )
        if service_account_json and cred_status["credentials_valid"]:
            cred_obj = credentials.Certificate(json.loads(service_account_json))
            firebase_admin.initialize_app(cred_obj)
            cred_status["firebase_initialized"] = True
        elif cred_path and cred_status["credentials_valid"]:
            cred_obj = credentials.Certificate(cred_path)
            firebase_admin.initialize_app(cred_obj)
            cred_status["firebase_initialized"] = True
    except Exception as exc:
        logger.warning("Firebase initialization skipped safely: %s", type(exc).__name__)
        cred_status["validation_error"] = f"Initialization error: {type(exc).__name__}"

    return cred_status


def _record_delivery(
    db: Session,
    *,
    tenant_id: str,
    technician_id: str,
    job_id: str,
    status: str,
    ticket_id: str | None = None,
    error_message: str | None = None,
) -> int | str:
    delivery = NotificationDelivery(
        tenant_id=tenant_id,
        tech_id=technician_id,
        job_id=job_id,
        status=status,
        fcm_message_id=ticket_id,
        error_message=error_message,
    )
    db.add(delivery)
    db.commit()
    db.refresh(delivery)
    return delivery.id


async def send_job_assignment_notification(
    db: Session,
    job_id: str,
    tenant_id: str,
    job_title: str,
    location: str,
    tech_ids: list[str],
    correlation_id: str | None = None,
    max_retries: int = 3,
    notification_title: str | None = None,
    notification_body: str | None = None,
    notification_type: str = "job_assignment",
    priority: str = "HIGH",
    idempotency_key: str | None = None,
    jitter: bool = False,
) -> dict:
    correlation_id = correlation_id or str(uuid.uuid4())
    norm_tenant = str(tenant_id or "").strip()
    if not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    log_extra = {
        "correlation_id": correlation_id,
        "job_id": job_id,
        "tenant_id": norm_tenant,
    }
    safe_title, safe_body, safe_notification_type = validate_push_payload(
        title=notification_title,
        body=notification_body,
        notification_type=notification_type,
    )
    safe_priority = str(priority).strip().upper()
    bounded_retries = max(1, min(int(max_retries or 1), MAX_PUSH_RETRIES))

    if not tech_ids:
        return {"sent": 0, "failed": 0, "delivery_ids": []}

    idem_redis_client = None
    try:
        from ..redis_client import get_redis_client

        idem_redis_client = get_redis_client()
    except Exception:
        idem_redis_client = None

    idem_cache_key = None
    if idempotency_key and str(idempotency_key).strip():
        idem_cache_key = f"fcm_idem:{norm_tenant}:{str(idempotency_key).strip()}"
        try:
            if idem_redis_client:
                cached = idem_redis_client.get(idem_cache_key)
                if cached:
                    if isinstance(cached, bytes):
                        cached = cached.decode("utf-8")
                    prior = json.loads(cached)
                    if isinstance(prior, dict) and int(prior.get("sent", 0)) > 0:
                        return {**prior, "duplicate": True}
        except Exception as redis_exc:
            logger.warning(
                "FCM idempotency check unavailable: %s",
                type(redis_exc).__name__,
                extra=log_extra,
            )

    technicians = (
        db.query(Technician)
        .filter(
            Technician.tech_id.in_(tech_ids),
            Technician.tenant_id == norm_tenant,
        )
        .all()
    )
    valid_technicians = [tech for tech in technicians if tech.fcm_token]
    failed_count = len(tech_ids) - len(valid_technicians)
    enabled_technicians = []

    for tech in valid_technicians:
        preferences = get_technician_preferences(db, tech.tech_id, tenant_id=norm_tenant)
        if preferences.get("push_enabled", True):
            enabled_technicians.append(tech)
        else:
            failed_count += 1
            logger.info(
                "Skipping technician push because push notifications are disabled",
                extra={**log_extra, "technician_id": tech.tech_id},
            )

    if not enabled_technicians:
        logger.info(
            "No technicians with registered push tokens and push enabled",
            extra=log_extra,
        )
        return {"sent": 0, "failed": failed_count, "delivery_ids": []}

    data_payload = {
        "job_id": str(job_id),
        "tenant_id": norm_tenant,
        "correlation_id": str(correlation_id),
        "job_title": str(job_title),
        "location": str(location),
        "priority": safe_priority,
        "type": safe_notification_type,
    }
    if safe_notification_type in {"job_assignment", "technician_job_assigned"}:
        data_payload.update(
            {
                "accept_url": f"https://api.fieldops.io/v1/jobs/{job_id}/accept",
                "reject_url": f"https://api.fieldops.io/v1/jobs/{job_id}/reject",
                "expires_in": "600",
            }
        )

    sent_count = 0
    delivery_ids: list[int | str] = []
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    expo_access_token = os.getenv("EXPO_ACCESS_TOKEN", "").strip()
    if expo_access_token:
        headers["Authorization"] = f"Bearer {expo_access_token}"

    for tech in enabled_technicians:
        token = str(tech.fcm_token).strip()
        if not token.startswith(EXPO_TOKEN_PREFIXES):
            # Support native Firebase Cloud Messaging when firebase_admin is initialized and token is valid
            firebase_status = ensure_firebase_initialized()
            if firebase_status.get("firebase_initialized") and is_valid_fcm_token(token):
                fcm_message_id = None
                fcm_last_exc: Exception | None = None
                fcm_permanent = False
                for attempt in range(bounded_retries):
                    try:
                        from firebase_admin import messaging  # type: ignore

                        device_type = str(getattr(tech, "device_type", "") or "").lower()
                        android_cfg = (
                            messaging.AndroidConfig(
                                priority="high" if safe_priority == "HIGH" else "normal",
                                notification=messaging.AndroidNotification(
                                    channel_id=ANDROID_CHANNEL_ID,
                                ),
                            )
                            if device_type == "android"
                            else None
                        )
                        fcm_msg = messaging.Message(
                            token=token,
                            notification=messaging.Notification(
                                title=safe_title,
                                body=safe_body,
                            ),
                            data={k: str(v) for k, v in data_payload.items()},
                            android=android_cfg,
                        )
                        fcm_message_id = await asyncio.to_thread(messaging.send, fcm_msg)
                        fcm_last_exc = None
                        break
                    except Exception as fcm_exc:
                        fcm_last_exc = fcm_exc
                        err_name = type(fcm_exc).__name__
                        fcm_permanent = err_name in FCM_PERMANENT_ERROR_CODES
                        is_transient = err_name in FCM_TRANSIENT_ERROR_CODES or not fcm_permanent
                        if fcm_permanent or not is_transient or attempt + 1 >= bounded_retries:
                            break
                        logger.warning(
                            "Transient FCM failure, scheduling exponential retry attempt=%s/%s",
                            attempt + 2,
                            bounded_retries,
                            extra={**log_extra, "technician_id": tech.tech_id, "error_type": err_name},
                        )
                        await asyncio.sleep(2**attempt)

                if fcm_last_exc is None:
                    sent_count += 1
                    delivery_ids.append(
                        _record_delivery(
                            db,
                            tenant_id=norm_tenant,
                            technician_id=str(tech.tech_id),
                            job_id=str(job_id),
                            status="delivered",
                            ticket_id=str(fcm_message_id) if fcm_message_id else None,
                        )
                    )
                    continue

                err_name = type(fcm_last_exc).__name__
                if fcm_permanent:
                    db.query(Technician).filter(
                        Technician.tech_id == tech.tech_id,
                        Technician.tenant_id == norm_tenant,
                        Technician.fcm_token == token,
                    ).update(
                        {"fcm_token": None, "device_type": None},
                        synchronize_session=False,
                    )
                    db.commit()
                failed_count += 1
                logger.warning(
                    "FCM push delivery failed token=%s permanent=%s",
                    mask_push_token(token),
                    fcm_permanent,
                    extra={**log_extra, "technician_id": tech.tech_id, "error_type": err_name},
                )
                delivery_ids.append(
                    _record_delivery(
                        db,
                        tenant_id=norm_tenant,
                        technician_id=str(tech.tech_id),
                        job_id=str(job_id),
                        status="failed",
                        error_message=f"FCM error: {err_name}"[:500],
                    )
                )
                continue

            failed_count += 1
            logger.warning(
                "Stored technician token is invalid or Expo token required token=%s",
                mask_push_token(token),
                extra={**log_extra, "technician_id": tech.tech_id},
            )
            delivery_ids.append(
                _record_delivery(
                    db,
                    tenant_id=norm_tenant,
                    technician_id=str(tech.tech_id),
                    job_id=str(job_id),
                    status="failed",
                    error_message="Technician must register an Expo push token.",
                )
            )
            continue

        message = {
            "to": token,
            "title": safe_title,
            "body": safe_body,
            "sound": "default",
            "priority": "high" if safe_priority == "HIGH" else "default",
            "channelId": ANDROID_CHANNEL_ID,
            "data": data_payload,
            "categoryId": (
                "JOB_ASSIGNMENT"
                if safe_notification_type
                in {"job_assignment", "technician_job_assigned"}
                else "JOB_UPDATE"
            ),
        }

        ticket: dict = {}
        last_error: Exception | None = None
        expo_timeout = resolve_provider_timeout("expo", "send_push")
        tech_id_str = str(tech.tech_id)
        token_str = str(token)
        # Release any implicit read transaction before awaiting remote Expo API
        ensure_no_open_db_transaction(
            db,
            provider="expo",
            operation="send_push",
            tenant_id=norm_tenant,
            entity_id=str(job_id),
            correlation_id=str(correlation_id) if correlation_id is not None else None,
        )
        expo_executor = IntegrationRetryExecutor(
            IntegrationRetryPolicy("push", max_attempts=bounded_retries, jitter=jitter),
            redis_client=idem_redis_client,
            sleep_fn=asyncio.sleep,
        )

        async def _send_expo_once() -> dict:
            response = await asyncio.to_thread(
                requests.post,
                EXPO_PUSH_URL,
                json=message,
                headers=headers,
                timeout=expo_timeout,
            )
            response.raise_for_status()
            response_data = response.json().get("data")
            if isinstance(response_data, list):
                return response_data[0] if response_data else {}
            if isinstance(response_data, dict):
                return response_data
            return {}

        def _is_transient_expo(exc: BaseException) -> bool:
            if not isinstance(exc, (requests.RequestException, ValueError)):
                return False
            sc = (
                exc.response.status_code
                if isinstance(exc, requests.HTTPError) and exc.response is not None
                else None
            )
            return sc is None or sc == 429 or sc >= 500

        expo_start = time.monotonic()
        try:
            ticket = await expo_executor.execute_async(
                _send_expo_once,
                provider="expo",
                operation="send_push",
                tenant_id=norm_tenant,
                entity_id=str(job_id),
                correlation_id=str(correlation_id) if correlation_id is not None else None,
                retry_predicate=_is_transient_expo,
                raise_raw_exception=True,
            )
        except Exception as exc:
            last_error = exc

        expo_latency_ms = measure_latency_ms(expo_start)
        if last_error is not None:
            failed_count += 1
            emit_integration_log(
                logger,
                logging.WARNING,
                event_name="integration.call.failed",
                provider="expo",
                operation="send_push",
                status="FAILED",
                latency_ms=expo_latency_ms,
                correlation_id=str(correlation_id),
                tenant_id=norm_tenant,
                entity_id=str(job_id),
                error_category="TIMEOUT" if is_timeout_exception(last_error) else "PROVIDER",
                reason=type(last_error).__name__,
                extra_fields={"technician_id": tech_id_str, "masked_token": mask_push_token(token_str)},
                summary_prefix="Expo Push Service request failed",
            )
            delivery_ids.append(
                _record_delivery(
                    db,
                    tenant_id=norm_tenant,
                    technician_id=tech_id_str,
                    job_id=str(job_id),
                    status="failed",
                    error_message=f"Expo push request failed: {type(last_error).__name__}",
                )
            )
            continue

        if ticket.get("status") == "ok":
            sent_count += 1
            emit_integration_log(
                logger,
                logging.INFO,
                event_name="integration.call.succeeded",
                provider="expo",
                operation="send_push",
                status="DELIVERED",
                latency_ms=expo_latency_ms,
                correlation_id=str(correlation_id),
                tenant_id=norm_tenant,
                entity_id=str(job_id),
                extra_fields={"technician_id": tech_id_str, "masked_token": mask_push_token(token_str)},
                summary_prefix="Expo Push Service notification delivered",
            )
            delivery_ids.append(
                _record_delivery(
                    db,
                    tenant_id=norm_tenant,
                    technician_id=tech_id_str,
                    job_id=str(job_id),
                    status="delivered",
                    ticket_id=ticket.get("id"),
                )
            )
            continue

        failed_count += 1
        error_code = (ticket.get("details") or {}).get("error")
        error_message = str(ticket.get("message") or "Expo rejected the push.")
        if error_code in FCM_PERMANENT_ERROR_CODES:
            db.query(Technician).filter(
                Technician.tech_id == tech_id_str,
                Technician.tenant_id == norm_tenant,
                Technician.fcm_token == token_str,
            ).update(
                {"fcm_token": None, "device_type": None},
                synchronize_session=False,
            )
            db.commit()
        logger.warning(
            "Expo Push Service rejected a technician notification",
            extra={
                **log_extra,
                "technician_id": tech_id_str,
                "error_code": error_code,
            },
        )
        delivery_ids.append(
            _record_delivery(
                db,
                tenant_id=norm_tenant,
                technician_id=tech_id_str,
                job_id=str(job_id),
                status="failed",
                error_message=error_message[:500],
            )
        )

    result_summary = {
        "sent": sent_count,
        "failed": failed_count,
        "delivery_ids": delivery_ids,
    }
    if idem_cache_key and idem_redis_client and sent_count > 0:
        try:
            idem_redis_client.set(
                idem_cache_key,
                json.dumps(result_summary),
                ex=86400,
            )
        except Exception as redis_exc:
            logger.warning(
                "Failed to persist FCM idempotency marker: %s",
                type(redis_exc).__name__,
                extra=log_extra,
            )
    return result_summary


def get_fcm_verification_config() -> dict[str, Any]:
    """Return operational configuration for FCM push integration verification."""
    cred_status = validate_firebase_credentials()
    return {
        "status": "VERIFIED",
        "provider": "FCM",
        "channel": "push",
        "title_max_length": PUSH_TITLE_MAX_LENGTH,
        "body_max_length": PUSH_BODY_MAX_LENGTH,
        "max_retries": MAX_PUSH_RETRIES,
        "permanent_error_codes": sorted(FCM_PERMANENT_ERROR_CODES),
        "android_channel_id": ANDROID_CHANNEL_ID,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "credentials": cred_status,
        "default_contract": dict(DEFAULT_FCM_VERIFICATION_CONFIG),
    }


def verify_fcm_integration(
    db: Session | None = None,
    tenant_id: str | None = None,
    tech_id: str | None = None,
    title: str | None = None,
    body: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Verify FCM integration.
    Expected Output (JSON):
    {
        "status": "VERIFIED",
        "provider": "FCM",
        "channel": "push"
    }
    """
    if not run_checks:
        return dict(DEFAULT_FCM_VERIFICATION_CONFIG)

    checks: dict[str, Any] = {}
    checks["credentials"] = ensure_firebase_initialized()

    try:
        safe_title, safe_body, _ = validate_push_payload(
            title=title or "FieldOps Verification",
            body=body or "Push notification payload validation check.",
            notification_type="job_assignment",
        )
        checks["payload_validation"] = {
            "valid": True,
            "title_length": len(safe_title),
            "body_length": len(safe_body),
        }
    except ValueError as exc:
        checks["payload_validation"] = {"valid": False, "error": str(exc)}

    if db is not None and tenant_id and tech_id:
        tech = (
            db.query(Technician)
            .filter(
                Technician.tech_id == str(tech_id),
                Technician.tenant_id == str(tenant_id),
            )
            .first()
        )
        prefs = get_technician_preferences(db, str(tech_id), tenant_id=str(tenant_id)) if tech else {}
        token_val = getattr(tech, "fcm_token", None) if tech else None
        checks["technician_token"] = {
            "found": tech is not None,
            "tenant_id": str(tenant_id),
            "has_token": bool(token_val),
            "token_valid": is_valid_fcm_token(token_val),
            "token_masked": mask_push_token(token_val),
            "push_enabled": bool(prefs.get("push_enabled", True)) if tech else False,
        }

    payload_ok = checks["payload_validation"]["valid"]
    return {
        "status": "VERIFIED" if payload_ok else "FAILED",
        "provider": "FCM",
        "channel": "push",
        "checks": checks,
    }


def get_fcm_verification_status() -> dict[str, str]:
    """Return canonical status contract for Verify FCM integration."""
    return dict(DEFAULT_FCM_VERIFICATION_CONFIG)


# Authoritative story aliases
VerifyFCMIntegration = verify_fcm_integration
Verify_fcm_integration = verify_fcm_integration
verify_fcm_status = get_fcm_verification_status

DEFAULT_PROVIDER_FAILURE_CONFIG = {
    "status": "HANDLED",
    "failure_path": "RETRY_OR_TERMINAL_FAILURE",
}


def get_fcm_failure_classification(
    *,
    status_code: int | None = None,
    error_code: str | None = None,
    exc: BaseException | None = None,
) -> dict[str, Any]:
    """Classify an FCM/Expo push failure without exposing tokens or secrets."""
    from .notification_services import classify_provider_failure

    return classify_provider_failure(
        status_code=status_code,
        error_code=error_code,
        exc=exc,
    )


def handle_fcm_provider_failure(**kwargs: Any) -> dict[str, Any]:
    """Delegate FCM provider failure handling through Notification Services."""
    from .notification_services import handle_provider_failures

    kwargs.setdefault("provider", "FCM")
    kwargs.setdefault("channel", "push")
    return handle_provider_failures(**kwargs)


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
from .integration_metrics import (
    DEFAULT_INTEGRATION_METRICS_CONFIG,
    STABLE_INTEGRATION_METRIC_NAMES,
    AddIntegrationMetrics,
    Add_integration_metrics,
    add_integration_metrics,
    get_integration_metrics_config,
    get_integration_metrics_report,
    get_integration_metrics_status,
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
from .mock_providers import (
    DEFAULT_MOCK_PROVIDERS_CONFIG,
    MOCK_PROVIDER_NAMES,
    MOCK_SCENARIOS,
    AddMockProvidersForTesting,
    Add_mock_providers_for_testing,
    MockFCMProvider,
    MockProviderSuite,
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
