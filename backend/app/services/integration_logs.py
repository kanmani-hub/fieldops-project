"""
Structured, Correlation-Aware Integration Logging Boundary.

Provides consistent event names, required telemetry fields
(provider, operation, status, latency_ms, correlation_id), retry tracing,
and strict secret / credential / message-body / PII redaction across
outbound third-party provider calls.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
import time
import uuid
from typing import Any

from ..context import correlation_id_ctx
from .integration_errors import sanitize_integration_error

logger = logging.getLogger("fieldops")

REQUIRED_INTEGRATION_LOG_FIELDS: tuple[str, ...] = (
    "provider",
    "operation",
    "status",
    "latency_ms",
    "correlation_id",
)

DEFAULT_INTEGRATION_LOGS_CONFIG: dict[str, Any] = {
    "status": "ENABLED",
    "fields": list(REQUIRED_INTEGRATION_LOG_FIELDS),
}

INTEGRATION_LOG_EVENTS: tuple[str, ...] = (
    "integration.call.started",
    "integration.call.succeeded",
    "integration.call.retried",
    "integration.call.fallback",
    "integration.call.failed",
)

_FORBIDDEN_LOG_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "auth_token",
        "authtoken",
        "secret",
        "password",
        "passwd",
        "private_key",
        "client_secret",
        "service_account_json",
        "expo_access_token",
        "access_token",
        "token",
        "account_sid",
        "body",
        "message_body",
        "html_body",
        "plain_text",
        "subject",
        "content",
        "to_email",
        "from_email",
        "recipient_email",
        "customer_email",
        "to_number",
        "from_number",
        "recipient",
        "phone",
        "phone_number",
        "customer_phone",
        "address",
        "street_address",
        "origin",
        "destination",
        "lat",
        "lng",
        "latitude",
        "longitude",
        "fcm_token",
        "device_token",
    }
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<![\w-])(?:\+\d{7,15}|(?:\+?\d{1,3}[\s.-]?)?\(?\d{3,5}\)?[\s.-]\d{3,4}[\s.-]\d{4})(?![\w-])"
)
_COORD_PAIR_RE = re.compile(r"(?<![\w.])-?\d{1,3}\.\d{3,},\s*-?\d{1,3}\.\d{3,}(?![\w.])")


def sanitize_log_text(raw_value: Any, *, fallback: str = "") -> str:
    """
    Redact API keys, auth tokens, URLs with credentials, emails, phone numbers,
    and coordinate pairs from free-form log strings.
    """
    if raw_value is None:
        return fallback
    text = sanitize_integration_error(raw_value, fallback=fallback)
    if not text:
        return fallback
    text = _EMAIL_RE.sub("***@***", text)
    text = _PHONE_RE.sub("***", text)
    text = _COORD_PAIR_RE.sub("<redacted_coords>", text)
    return text[:400]


def sanitize_log_extra(extra: Mapping[str, Any] | None) -> dict[str, Any]:
    """Filter out forbidden PII/secret keys and sanitize remaining string values."""
    if not extra:
        return {}
    clean: dict[str, Any] = {}
    for key, val in extra.items():
        key_str = str(key).strip()
        if not key_str or key_str.lower() in _FORBIDDEN_LOG_KEYS:
            continue
        if isinstance(val, str):
            clean[key_str] = sanitize_log_text(val, fallback="")
        elif isinstance(val, (int, float, bool)) or val is None:
            clean[key_str] = val
        elif isinstance(val, Mapping):
            clean[key_str] = sanitize_log_extra(val)
        else:
            clean[key_str] = sanitize_log_text(str(val), fallback="")
    return clean


def resolve_log_correlation_id(correlation_id: str | None = None) -> str:
    """Resolve an explicit correlation ID or fall back safely to request context / UUID."""
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    ctx_corr = correlation_id_ctx.get()
    if ctx_corr and str(ctx_corr).strip():
        return str(ctx_corr).strip()
    return str(uuid.uuid4())


def measure_latency_ms(start_monotonic: float) -> int:
    """Compute elapsed non-negative integer latency in milliseconds from monotonic start."""
    elapsed_ms = int(round((time.monotonic() - float(start_monotonic)) * 1000.0))
    return max(0, elapsed_ms)


def build_integration_log_record(
    *,
    event_name: str,
    provider: str,
    operation: str,
    status: str,
    latency_ms: int | float,
    correlation_id: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    attempt: int | None = None,
    max_attempts: int | None = None,
    error_category: str | None = None,
    reason: str | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and construct a structured, redacted integration log payload."""
    clean_event = str(event_name or "").strip()
    if clean_event not in INTEGRATION_LOG_EVENTS:
        raise ValueError(
            f"Unsupported integration log event '{event_name}'. Must be one of {list(INTEGRATION_LOG_EVENTS)}."
        )
    clean_provider = str(provider or "").strip().lower()
    if not clean_provider:
        raise ValueError("provider must not be empty.")
    clean_operation = str(operation or "").strip().lower()
    if not clean_operation:
        raise ValueError("operation must not be empty.")
    clean_status = str(status or "").strip().upper()
    if not clean_status:
        raise ValueError("status must not be empty.")
    try:
        latency_val = max(0, int(round(float(latency_ms))))
    except (TypeError, ValueError) as exc:
        raise ValueError("latency_ms must be a non-negative number.") from exc

    resolved_corr = resolve_log_correlation_id(correlation_id)

    record: dict[str, Any] = {
        "event_name": clean_event,
        "provider": clean_provider,
        "operation": clean_operation,
        "status": clean_status,
        "latency_ms": latency_val,
        "correlation_id": resolved_corr,
    }
    if tenant_id is not None and str(tenant_id).strip():
        record["tenant_id"] = str(tenant_id).strip()
    if entity_id is not None and str(entity_id).strip():
        record["entity_id"] = str(entity_id).strip()
    if attempt is not None:
        record["attempt"] = max(1, int(attempt))
    if max_attempts is not None:
        record["max_attempts"] = max(1, int(max_attempts))
    if error_category is not None and str(error_category).strip():
        record["error_category"] = str(error_category).strip().upper()
    if reason is not None and str(reason).strip():
        record["safe_reason"] = sanitize_log_text(reason, fallback="provider_event")

    sanitized_extra = sanitize_log_extra(extra_fields)
    for k, v in sanitized_extra.items():
        if k not in record:
            record[k] = v

    return record


def emit_integration_log(
    target_logger: logging.Logger | None,
    level: int,
    *,
    event_name: str,
    provider: str,
    operation: str,
    status: str,
    latency_ms: int | float,
    correlation_id: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    attempt: int | None = None,
    max_attempts: int | None = None,
    error_category: str | None = None,
    reason: str | None = None,
    extra_fields: Mapping[str, Any] | None = None,
    summary_prefix: str | None = None,
) -> dict[str, Any]:
    """Emit a consistent, sanitized structured integration log record."""
    log_obj = target_logger if target_logger is not None else logger
    payload = build_integration_log_record(
        event_name=event_name,
        provider=provider,
        operation=operation,
        status=status,
        latency_ms=latency_ms,
        correlation_id=correlation_id,
        tenant_id=tenant_id,
        entity_id=entity_id,
        attempt=attempt,
        max_attempts=max_attempts,
        error_category=error_category,
        reason=reason,
        extra_fields=extra_fields,
    )
    prefix = f"{summary_prefix} | " if summary_prefix else ""
    attempt_suffix = (
        f" attempt={payload['attempt']}/{payload['max_attempts']}"
        if "attempt" in payload and "max_attempts" in payload
        else ""
    )
    cat_suffix = f" error_category={payload['error_category']}" if "error_category" in payload else ""
    tenant_suffix = f" tenant_id={payload['tenant_id']}" if "tenant_id" in payload else ""
    log_obj.log(
        level,
        f"{prefix}event=%s provider=%s operation=%s status=%s latency_ms=%s correlation_id=%s{tenant_suffix}{attempt_suffix}{cat_suffix}",
        payload["event_name"],
        payload["provider"],
        payload["operation"],
        payload["status"],
        payload["latency_ms"],
        payload["correlation_id"],
        extra=payload,
    )
    return payload


def get_integration_logs_status() -> dict[str, Any]:
    """Return canonical status contract for Add integration logs."""
    return {
        "status": DEFAULT_INTEGRATION_LOGS_CONFIG["status"],
        "fields": list(REQUIRED_INTEGRATION_LOG_FIELDS),
    }


def get_integration_logs_config(
    *,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return operational configuration for structured integration logging."""
    resolved_corr = resolve_log_correlation_id(correlation_id)
    return {
        "status": "ENABLED",
        "fields": list(REQUIRED_INTEGRATION_LOG_FIELDS),
        "events": list(INTEGRATION_LOG_EVENTS),
        "secrets_and_pii_redacted": True,
        "message_bodies_excluded": True,
        "retry_correlation_tracing_enabled": True,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_integration_logs_status(),
    }


def add_integration_logs(
    *,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add integration logs.
    Expected Output (JSON):
    {
        "status": "ENABLED",
        "fields": ["provider", "operation", "status", "latency_ms", "correlation_id"]
    }
    """
    if (
        not run_checks
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return get_integration_logs_status()

    cfg = get_integration_logs_config(
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "ENABLED",
        "fields": list(REQUIRED_INTEGRATION_LOG_FIELDS),
        "events": list(INTEGRATION_LOG_EVENTS),
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["correlation_id"],
        "config": cfg,
    }


AddIntegrationLogs = add_integration_logs
Add_integration_logs = add_integration_logs
