"""
Common Integration Error Model & Handling Boundary.

Standardizes error classification, secret/credential scrubbing, internal diagnostics
retention, and safe application-level error responses across notifications, maps, AI,
and future third-party providers.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from enum import Enum
from typing import Any

from pydantic import ValidationError

from ..context import correlation_id_ctx

logger = logging.getLogger("fieldops")


class IntegrationErrorCategory(str, Enum):
    TIMEOUT = "TIMEOUT"
    AUTH = "AUTH"
    RATE_LIMIT = "RATE_LIMIT"
    VALIDATION = "VALIDATION"
    PROVIDER = "PROVIDER"
    NETWORK = "NETWORK"


DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG: dict[str, Any] = {
    "status": "STANDARDIZED",
    "error_categories": [
        IntegrationErrorCategory.TIMEOUT.value,
        IntegrationErrorCategory.AUTH.value,
        IntegrationErrorCategory.RATE_LIMIT.value,
        IntegrationErrorCategory.VALIDATION.value,
        IntegrationErrorCategory.PROVIDER.value,
        IntegrationErrorCategory.NETWORK.value,
    ],
}

_CATEGORY_HTTP_STATUS: dict[IntegrationErrorCategory, int] = {
    IntegrationErrorCategory.TIMEOUT: 504,
    IntegrationErrorCategory.AUTH: 502,
    IntegrationErrorCategory.RATE_LIMIT: 429,
    IntegrationErrorCategory.VALIDATION: 422,
    IntegrationErrorCategory.PROVIDER: 502,
    IntegrationErrorCategory.NETWORK: 503,
}

_CATEGORY_RETRYABLE: dict[IntegrationErrorCategory, bool] = {
    IntegrationErrorCategory.TIMEOUT: True,
    IntegrationErrorCategory.AUTH: False,
    IntegrationErrorCategory.RATE_LIMIT: True,
    IntegrationErrorCategory.VALIDATION: False,
    IntegrationErrorCategory.PROVIDER: True,
    IntegrationErrorCategory.NETWORK: True,
}

_CATEGORY_SAFE_MESSAGES: dict[IntegrationErrorCategory, str] = {
    IntegrationErrorCategory.TIMEOUT: "Upstream integration timed out.",
    IntegrationErrorCategory.AUTH: "Upstream integration authentication or authorization failed.",
    IntegrationErrorCategory.RATE_LIMIT: "Upstream integration rate limit or quota exceeded.",
    IntegrationErrorCategory.VALIDATION: "Integration request parameters failed validation.",
    IntegrationErrorCategory.PROVIDER: "Upstream integration provider encountered an error.",
    IntegrationErrorCategory.NETWORK: "Upstream integration network transport failed.",
}

_KEY_QUERY_RE = re.compile(r"([?&](?:key|api_key|token|auth_token|secret|password)=)[^&\s]+", re.IGNORECASE)
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b")
_SENDGRID_KEY_RE = re.compile(r"\bSG\.[A-Za-z0-9._-]{8,}\b")
_TWILIO_CRED_RE = re.compile(r"\b(?:AC|SK)[0-9a-fA-F]{16,}\b")
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_URL_CRED_RE = re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|auth[_-]?token|secret|password|private[_-]?key|client[_-]?secret)\s*[:=]\s*['\"]?[^\s'\";,}]+",
    re.IGNORECASE,
)


def sanitize_integration_error(raw_error: object, *, fallback: str = "Upstream integration error") -> str:
    """Redact API keys, tokens, credentials, and query secrets from error messages."""
    text = str(raw_error or "").strip()
    if not text:
        return fallback
    text = _KEY_QUERY_RE.sub(r"\1***", text)
    text = _URL_CRED_RE.sub(r"\1***:***@", text)
    text = _GOOGLE_API_KEY_RE.sub("AIza***", text)
    text = _SENDGRID_KEY_RE.sub("SG.***", text)
    text = _TWILIO_CRED_RE.sub("***", text)
    text = _BEARER_TOKEN_RE.sub(r"\1 ***", text)
    text = _KV_SECRET_RE.sub(r"\1=***", text)
    return text[:400]


class IntegrationError(RuntimeError):
    """
    Standardized application-level error for external provider integrations.
    Preserves sanitized diagnostic metadata internally while exposing a safe API payload.
    """

    def __init__(
        self,
        message: str,
        *,
        category: IntegrationErrorCategory | str = IntegrationErrorCategory.PROVIDER,
        provider: str = "unknown",
        operation: str = "execute",
        retryable: bool | None = None,
        http_status: int | None = None,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        internal_diagnostics: dict[str, Any] | None = None,
    ) -> None:
        resolved_cat = (
            category
            if isinstance(category, IntegrationErrorCategory)
            else _map_string_to_category(str(category))
        )
        safe_msg = sanitize_integration_error(
            message,
            fallback=_CATEGORY_SAFE_MESSAGES[resolved_cat],
        )
        super().__init__(safe_msg)
        self.category: IntegrationErrorCategory = resolved_cat
        self.error_category: str = resolved_cat.value
        self.provider: str = str(provider or "unknown").strip() or "unknown"
        self.operation: str = str(operation or "execute").strip() or "execute"
        self.safe_message: str = safe_msg
        self.retryable: bool = _CATEGORY_RETRYABLE[resolved_cat] if retryable is None else bool(retryable)
        self.http_status: int = _CATEGORY_HTTP_STATUS[resolved_cat] if http_status is None else int(http_status)
        self.tenant_id: str | None = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
        self.entity_id: str | None = str(entity_id).strip() if entity_id and str(entity_id).strip() else None
        self.correlation_id: str = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (correlation_id_ctx.get() or str(uuid.uuid4()))
        )
        raw_diag = dict(internal_diagnostics or {})
        self.internal_diagnostics: dict[str, Any] = {
            k: sanitize_integration_error(v, fallback="") if isinstance(v, str) else v
            for k, v in raw_diag.items()
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe application-level error payload (never leaks secrets or raw credentials)."""
        return {
            "status": "ERROR",
            "error_category": self.category.value,
            "message": self.safe_message,
            "provider": self.provider,
            "operation": self.operation,
            "retryable": self.retryable,
            "http_status": self.http_status,
            "tenant_id": self.tenant_id,
            "entity_id": self.entity_id,
            "correlation_id": self.correlation_id,
        }


_STRING_CATEGORY_MAP: dict[str, IntegrationErrorCategory] = {
    "timeout": IntegrationErrorCategory.TIMEOUT,
    "maps_timeout": IntegrationErrorCategory.TIMEOUT,
    "deadline_exceeded": IntegrationErrorCategory.TIMEOUT,
    "provider_timeout": IntegrationErrorCategory.TIMEOUT,
    "auth": IntegrationErrorCategory.AUTH,
    "authentication": IntegrationErrorCategory.AUTH,
    "unauthorized": IntegrationErrorCategory.AUTH,
    "forbidden": IntegrationErrorCategory.AUTH,
    "request_denied": IntegrationErrorCategory.AUTH,
    "invalidcredentials": IntegrationErrorCategory.AUTH,
    "thirdpartyautherror": IntegrationErrorCategory.AUTH,
    "20003": IntegrationErrorCategory.AUTH,
    "rate_limit": IntegrationErrorCategory.RATE_LIMIT,
    "maps_quota": IntegrationErrorCategory.RATE_LIMIT,
    "over_query_limit": IntegrationErrorCategory.RATE_LIMIT,
    "over_daily_limit": IntegrationErrorCategory.RATE_LIMIT,
    "quotaexceedederror": IntegrationErrorCategory.RATE_LIMIT,
    "toomanyrequests": IntegrationErrorCategory.RATE_LIMIT,
    "validation": IntegrationErrorCategory.VALIDATION,
    "validation_error": IntegrationErrorCategory.VALIDATION,
    "invalid_request": IntegrationErrorCategory.VALIDATION,
    "messagetoobig": IntegrationErrorCategory.VALIDATION,
    "network": IntegrationErrorCategory.NETWORK,
    "network_error": IntegrationErrorCategory.NETWORK,
    "maps_unavailable": IntegrationErrorCategory.NETWORK,
    "connectionerror": IntegrationErrorCategory.NETWORK,
    "provider": IntegrationErrorCategory.PROVIDER,
    "provider_failure": IntegrationErrorCategory.PROVIDER,
    "provider_server_error": IntegrationErrorCategory.PROVIDER,
    "permanent_recipient": IntegrationErrorCategory.PROVIDER,
    "maps_error": IntegrationErrorCategory.PROVIDER,
}


def _map_string_to_category(raw: str | None) -> IntegrationErrorCategory:
    if not raw:
        return IntegrationErrorCategory.PROVIDER
    norm = raw.strip().lower().replace("-", "_").replace(" ", "_")
    return _STRING_CATEGORY_MAP.get(norm, IntegrationErrorCategory.PROVIDER)


def classify_integration_error(
    exc: BaseException | None = None,
    *,
    status_code: int | None = None,
    error_code: str | None = None,
    category_hint: str | None = None,
) -> IntegrationErrorCategory:
    """Normalize provider exceptions, HTTP status codes, and error codes into canonical categories."""
    if isinstance(exc, IntegrationError):
        return exc.category

    if category_hint:
        norm_hint = category_hint.strip().lower().replace("-", "_").replace(" ", "_")
        if norm_hint in _STRING_CATEGORY_MAP:
            return _STRING_CATEGORY_MAP[norm_hint]

    resolved_status = status_code
    if resolved_status is None and exc is not None:
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None) is not None:
            resolved_status = int(resp.status_code)
        else:
            raw_sc = getattr(exc, "status_code", None)
            if isinstance(raw_sc, int):
                resolved_status = raw_sc
            elif isinstance(raw_sc, str) and raw_sc.isdigit():
                resolved_status = int(raw_sc)

    resolved_code = str(error_code).strip() if error_code is not None else ""
    if not resolved_code and exc is not None:
        raw_sc = getattr(exc, "status_code", None)
        if isinstance(raw_sc, str) and not raw_sc.isdigit():
            resolved_code = raw_sc.strip()
        elif getattr(exc, "error_code", None):
            resolved_code = str(getattr(exc, "error_code")).strip()

    exc_name = type(exc).__name__ if exc is not None else ""

    if (
        isinstance(exc, (TimeoutError, asyncio.TimeoutError))
        or exc_name in {"TimeoutError", "Timeout", "ConnectTimeout", "ReadTimeout", "DeadlineExceededError"}
        or resolved_status in {408, 504}
        or resolved_code.lower() in {"maps_timeout", "deadlineexceedederror", "timeout"}
    ):
        return IntegrationErrorCategory.TIMEOUT

    if resolved_status in {401, 403} or resolved_code.lower().replace("-", "_") in {
        "request_denied",
        "invalidcredentials",
        "thirdpartyautherror",
        "20003",
        "auth_failed",
    }:
        return IntegrationErrorCategory.AUTH

    if resolved_status == 429 or resolved_code.lower().replace("-", "_") in {
        "maps_quota",
        "over_query_limit",
        "over_daily_limit",
        "quotaexceedederror",
        "toomanyrequests",
        "rate_limit",
    }:
        return IntegrationErrorCategory.RATE_LIMIT

    if (
        isinstance(exc, (ValueError, TypeError, ValidationError))
        or resolved_status in {400, 413, 422}
        or resolved_code.lower().replace("-", "_") in {"invalid_request", "messagetoobig", "validation_error"}
    ):
        return IntegrationErrorCategory.VALIDATION

    if (
        isinstance(exc, (ConnectionError, OSError))
        or exc_name in {"ConnectionError", "ClientConnectorError", "ClientOSError"}
        or resolved_code.lower().replace("-", "_") in {"maps_unavailable", "network_error"}
    ):
        return IntegrationErrorCategory.NETWORK

    if resolved_code:
        mapped = _map_string_to_category(resolved_code)
        if mapped != IntegrationErrorCategory.PROVIDER:
            return mapped

    return IntegrationErrorCategory.PROVIDER


def normalize_integration_error(
    exc: BaseException | None = None,
    *,
    provider: str = "unknown",
    operation: str = "execute",
    status_code: int | None = None,
    error_code: str | None = None,
    category_hint: str | None = None,
    message: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> IntegrationError:
    """Convert any provider exception or error metadata into a safe IntegrationError."""
    if isinstance(exc, IntegrationError):
        return exc

    category = classify_integration_error(
        exc,
        status_code=status_code,
        error_code=error_code,
        category_hint=category_hint,
    )
    resolved_corr = (
        str(correlation_id).strip()
        if correlation_id and str(correlation_id).strip()
        else (correlation_id_ctx.get() or str(uuid.uuid4()))
    )
    safe_diag_msg = sanitize_integration_error(
        message if message is not None else (str(exc) if exc is not None else None),
        fallback=_CATEGORY_SAFE_MESSAGES[category],
    )
    diagnostics: dict[str, Any] = {
        "exception_type": type(exc).__name__ if exc is not None else None,
        "provider_status_code": status_code,
        "provider_error_code": sanitize_integration_error(error_code, fallback="") if error_code else None,
        "diagnostic_detail": safe_diag_msg,
    }
    safe_public_msg = _CATEGORY_SAFE_MESSAGES[category]
    return IntegrationError(
        safe_public_msg,
        category=category,
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=resolved_corr,
        internal_diagnostics=diagnostics,
    )


def handle_integration_error(
    exc: BaseException | None = None,
    *,
    provider: str = "unknown",
    operation: str = "execute",
    status_code: int | None = None,
    error_code: str | None = None,
    category_hint: str | None = None,
    message: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    raise_error: bool = False,
) -> dict[str, Any]:
    """
    Centralized boundary handler that records sanitized internal diagnostics in logs
    and either raises IntegrationError or returns its safe public dict.
    """
    err = normalize_integration_error(
        exc,
        provider=provider,
        operation=operation,
        status_code=status_code,
        error_code=error_code,
        category_hint=category_hint,
        message=message,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    log_fn = logger.warning if err.retryable else logger.error
    log_fn(
        "Third-party integration error: provider=%s operation=%s category=%s detail=%s",
        err.provider,
        err.operation,
        err.category.value,
        err.internal_diagnostics.get("diagnostic_detail", err.safe_message),
        extra={
            "provider": err.provider,
            "operation": err.operation,
            "error_category": err.category.value,
            "retryable": err.retryable,
            "tenant_id": err.tenant_id,
            "entity_id": err.entity_id,
            "correlation_id": err.correlation_id,
            "provider_status_code": err.internal_diagnostics.get("provider_status_code"),
            "provider_error_code": err.internal_diagnostics.get("provider_error_code"),
        },
    )
    if raise_error:
        raise err from exc
    return err.to_public_dict()


def get_common_integration_error_status() -> dict[str, Any]:
    """Return canonical status contract for Add common integration error handling."""
    return {
        "status": DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG["status"],
        "error_categories": list(DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG["error_categories"]),
    }


def get_common_integration_error_config(
    *,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return operational configuration for standardized third-party integration errors."""
    resolved_corr = (
        str(correlation_id).strip()
        if correlation_id and str(correlation_id).strip()
        else (correlation_id_ctx.get() or str(uuid.uuid4()))
    )
    return {
        **get_common_integration_error_status(),
        "supported_providers": ["google_maps", "fcm", "twilio", "sendgrid", "smtp", "ai_communication"],
        "preserves_internal_diagnostics": True,
        "redacts_secrets_and_credentials": True,
        "retryable_categories": [cat.value for cat, retry in _CATEGORY_RETRYABLE.items() if retry],
        "tenant_id": tenant_id,
        "correlation_id": resolved_corr,
        "default_contract": get_common_integration_error_status(),
    }


def add_common_integration_error_handling(
    *,
    exc: BaseException | None = None,
    provider: str | None = None,
    operation: str | None = None,
    status_code: int | None = None,
    error_code: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add common integration error handling.
    Expected Output (JSON):
    {
        "status": "STANDARDIZED",
        "error_categories": ["TIMEOUT", "AUTH", "RATE_LIMIT", "VALIDATION", "PROVIDER", "NETWORK"]
    }
    """
    has_input = any(val is not None for val in (exc, provider, status_code, error_code))
    if not run_checks and not has_input:
        return get_common_integration_error_status()

    handled = (
        handle_integration_error(
            exc,
            provider=provider or "unknown",
            operation=operation or "execute",
            status_code=status_code,
            error_code=error_code,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
            raise_error=False,
        )
        if has_input
        else None
    )
    cfg = get_common_integration_error_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **get_common_integration_error_status(),
        "handled_error": handled,
        "config": cfg,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["correlation_id"],
    }


AddCommonIntegrationErrorHandling = add_common_integration_error_handling
Add_common_integration_error_handling = add_common_integration_error_handling
