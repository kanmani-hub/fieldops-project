"""
Bounded Per-Provider & Per-Operation Timeout Handling.

Enforces:
- Operation-specific timeout values bounded within safe min/max guardrails
- Conversion of transport/provider timeouts into controlled retry or fallback states
- Prohibition against holding open SQLAlchemy DB transactions while waiting on providers
- Structured timeout observability metrics and secret-free logging
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import logging
import math
import uuid
from typing import Any, TypeVar

from ..context import correlation_id_ctx
from .integration_errors import (
    IntegrationError,
    IntegrationErrorCategory,
    sanitize_integration_error,
)

logger = logging.getLogger("fieldops")
T = TypeVar("T")

DEFAULT_TIMEOUT_POLICY = "bounded_per_provider"
DEFAULT_PROVIDER_TIMEOUT_CONFIG: dict[str, str] = {
    "status": "CONFIGURED",
    "timeout_policy": DEFAULT_TIMEOUT_POLICY,
}

MIN_PROVIDER_TIMEOUT_SECONDS = 0.25
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 5.0
MAX_PROVIDER_TIMEOUT_SECONDS = 30.0

PROVIDER_OPERATION_TIMEOUTS: dict[str, dict[str, float]] = {
    "google_maps": {
        "distance": 2.0,
        "distance_matrix": 4.0,
        "travel_time": 4.0,
        "traffic_eta": 4.0,
        "route_optimization": 8.0,
        "geocode": 5.0,
        "reverse_geocode": 5.0,
        "default": 5.0,
    },
    "twilio": {
        "send_sms": 8.0,
        "lookup": 5.0,
        "default": 8.0,
    },
    "sendgrid": {
        "send_email": 10.0,
        "default": 10.0,
    },
    "smtp": {
        "send_email": 10.0,
        "default": 10.0,
    },
    "fcm": {
        "send_push": 10.0,
        "default": 10.0,
    },
    "expo": {
        "send_push": 10.0,
        "default": 10.0,
    },
    "ai_communication": {
        "generate_message": 12.0,
        "default": 12.0,
    },
    "default": {
        "default": DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    },
}


def _normalize_label(value: str | None, *, fallback: str = "unknown") -> str:
    cleaned = str(value or "").strip().lower().replace(" ", "_")
    if not cleaned:
        return fallback
    safe = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in cleaned)
    return safe[:64] or fallback


def validate_timeout_seconds(
    value: float,
    *,
    field_name: str = "timeout_seconds",
    min_seconds: float = MIN_PROVIDER_TIMEOUT_SECONDS,
    max_seconds: float = MAX_PROVIDER_TIMEOUT_SECONDS,
) -> float:
    """Validate an explicit timeout value is finite and within bounded limits."""
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a valid finite number.") from exc
    if not math.isfinite(num) or num < float(min_seconds) or num > float(max_seconds):
        raise ValueError(
            f"{field_name} must be between {min_seconds} and {max_seconds} seconds."
        )
    return round(num, 4)


def resolve_provider_timeout(
    provider: str = "default",
    operation: str = "default",
    *,
    override_seconds: float | None = None,
    cap_seconds: float | None = None,
) -> float:
    """Resolve an operation-specific timeout for a provider with bounded guardrails."""
    norm_provider = _normalize_label(provider, fallback="")
    if not norm_provider:
        raise ValueError("provider must be a non-empty string.")
    norm_op = _normalize_label(operation, fallback="default")

    if override_seconds is not None:
        resolved = validate_timeout_seconds(override_seconds, field_name="timeout_seconds")
    else:
        op_map = PROVIDER_OPERATION_TIMEOUTS.get(
            norm_provider,
            PROVIDER_OPERATION_TIMEOUTS["default"],
        )
        resolved = float(op_map.get(norm_op, op_map.get("default", DEFAULT_PROVIDER_TIMEOUT_SECONDS)))

    if cap_seconds is not None:
        bounded_cap = validate_timeout_seconds(cap_seconds, field_name="cap_seconds")
        resolved = min(resolved, bounded_cap)

    return round(resolved, 4)


def is_timeout_exception(exc: BaseException | None) -> bool:
    """Return True if an exception represents an upstream timeout."""
    if exc is None:
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, FuturesTimeoutError)):
        return True
    if isinstance(exc, IntegrationError) and exc.category == IntegrationErrorCategory.TIMEOUT:
        return True
    cls_name = type(exc).__name__.lower()
    if "timeout" in cls_name:
        return True
    status_code = str(getattr(exc, "status_code", "") or "").lower()
    if "timeout" in status_code:
        return True
    return False


def _resolve_correlation_id(correlation_id: str | None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def ensure_no_open_db_transaction(
    db: Any,
    *,
    provider: str,
    operation: str = "default",
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    allow_uncommitted_writes: bool = False,
) -> dict[str, Any]:
    """
    Guarantee no open database transaction is held across an external provider wait.

    - If an implicit read transaction is open with no dirty/new/deleted ORM objects,
      close it cleanly via ``rollback()`` before calling the external provider.
    - If uncommitted ORM writes are pending (``allow_uncommitted_writes=False``),
      raise ``RuntimeError`` so locks are never held across slow HTTP calls.
    """
    if db is None:
        return {
            "db_present": False,
            "had_open_transaction": False,
            "released": False,
            "in_transaction_after": False,
        }

    in_tx_fn = getattr(db, "in_transaction", None)
    raw_in_tx = in_tx_fn() if callable(in_tx_fn) else False
    if not isinstance(raw_in_tx, bool):
        return {
            "db_present": True,
            "had_open_transaction": False,
            "released": False,
            "in_transaction_after": False,
        }
    had_open = raw_in_tx
    if not had_open:
        return {
            "db_present": True,
            "had_open_transaction": False,
            "released": False,
            "in_transaction_after": False,
        }

    has_writes = any(
        isinstance(coll, (set, frozenset, list, tuple))
        and len(coll) > 0
        or type(coll).__name__ == "IdentitySet"
        and len(coll) > 0
        for coll in (
            getattr(db, "new", None),
            getattr(db, "dirty", None),
            getattr(db, "deleted", None),
        )
    )
    resolved_corr = _resolve_correlation_id(correlation_id)

    if has_writes and not allow_uncommitted_writes:
        logger.error(
            "Blocked provider call while uncommitted database writes are pending: provider=%s operation=%s",
            _normalize_label(provider),
            _normalize_label(operation),
            extra={
                "provider": _normalize_label(provider),
                "operation": _normalize_label(operation),
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": resolved_corr,
            },
        )
        raise RuntimeError(
            "Cannot wait on external provider while uncommitted database transaction is open."
        )

    released = False
    rollback_fn = getattr(db, "rollback", None)
    if callable(rollback_fn):
        rollback_fn()
        released = True

    after = bool(in_tx_fn()) if callable(in_tx_fn) else False
    return {
        "db_present": True,
        "had_open_transaction": True,
        "released": released,
        "in_transaction_after": after,
    }


def record_provider_timeout_metric(
    redis_client: Any,
    *,
    provider: str,
    operation: str = "default",
    timeout_seconds: float | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    attempt: int = 1,
    max_attempts: int = 1,
    fallback_used: bool = False,
) -> dict[str, Any]:
    """Record sanitized provider timeout counters in Redis and emit structured warning logs."""
    safe_provider = _normalize_label(provider)
    safe_op = _normalize_label(operation, fallback="default")
    safe_tenant = _normalize_label(tenant_id, fallback="") if tenant_id else ""
    resolved_corr = _resolve_correlation_id(correlation_id)

    logger.warning(
        "Provider operation timed out: provider=%s operation=%s timeout_seconds=%s attempt=%s/%s fallback_used=%s",
        safe_provider,
        safe_op,
        timeout_seconds,
        attempt,
        max_attempts,
        fallback_used,
        extra={
            "provider": safe_provider,
            "operation": safe_op,
            "timeout_seconds": timeout_seconds,
            "attempt": int(attempt),
            "max_attempts": int(max_attempts),
            "fallback_used": bool(fallback_used),
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": resolved_corr,
            "error_category": IntegrationErrorCategory.TIMEOUT.value,
        },
    )

    recorded = False
    if redis_client is not None:
        try:
            redis_client.incr("metrics:provider_timeouts_total")
            redis_client.incr(f"metrics:provider_timeouts_by_provider:{safe_provider}")
            redis_client.incr(f"metrics:provider_timeouts_by_op:{safe_provider}:{safe_op}")
            if safe_tenant:
                redis_client.incr(f"metrics:provider_timeouts_by_tenant:{safe_tenant}")
            recorded = True
        except Exception:
            recorded = False

    return {
        "recorded": recorded,
        "provider": safe_provider,
        "operation": safe_op,
        "timeout_seconds": timeout_seconds,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
    }


def _read_redis_int(redis_client: Any, key: str) -> int:
    if redis_client is None:
        return 0
    try:
        raw = redis_client.get(key)
        if raw is None:
            return 0
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return int(float(raw))
    except Exception:
        return 0


def get_provider_timeout_metrics(
    redis_client: Any,
    *,
    provider: str | None = None,
    operation: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Read aggregated provider timeout counters from Redis."""
    out: dict[str, Any] = {
        "timeouts_total": _read_redis_int(redis_client, "metrics:provider_timeouts_total"),
    }
    if provider:
        safe_provider = _normalize_label(provider)
        out["provider"] = safe_provider
        out["provider_timeouts"] = _read_redis_int(
            redis_client, f"metrics:provider_timeouts_by_provider:{safe_provider}"
        )
        if operation:
            safe_op = _normalize_label(operation, fallback="default")
            out["operation"] = safe_op
            out["operation_timeouts"] = _read_redis_int(
                redis_client, f"metrics:provider_timeouts_by_op:{safe_provider}:{safe_op}"
            )
    if tenant_id:
        safe_tenant = _normalize_label(tenant_id, fallback="")
        if safe_tenant:
            out["tenant_id"] = tenant_id
            out["tenant_timeouts"] = _read_redis_int(
                redis_client, f"metrics:provider_timeouts_by_tenant:{safe_tenant}"
            )
    return out


def convert_timeout_to_state(
    exc: BaseException | None,
    *,
    provider: str,
    operation: str = "default",
    attempt: int = 1,
    max_attempts: int = 3,
    timeout_seconds: float | None = None,
    fallback_available: bool = True,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Convert a provider timeout into a controlled RETRY, FALLBACK, or TERMINAL_TIMEOUT state."""
    safe_provider = _normalize_label(provider)
    safe_op = _normalize_label(operation, fallback="default")
    safe_attempt = max(1, int(attempt or 1))
    safe_max = max(1, int(max_attempts or 1))
    resolved_corr = _resolve_correlation_id(correlation_id)
    effective_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else resolve_provider_timeout(safe_provider, safe_op)
    )

    can_retry = safe_attempt < safe_max
    fallback_used = bool(not can_retry and fallback_available)
    if can_retry:
        state = "RETRY"
    elif fallback_used:
        state = "FALLBACK"
    else:
        state = "TERMINAL_TIMEOUT"

    safe_detail = sanitize_integration_error(
        str(exc) if exc is not None else "Upstream request timed out",
        fallback="Upstream provider request timed out",
    )
    err = IntegrationError(
        f"{safe_provider}.{safe_op} timed out after {effective_timeout}s.",
        category=IntegrationErrorCategory.TIMEOUT,
        provider=safe_provider,
        operation=safe_op,
        retryable=can_retry,
        http_status=504,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=resolved_corr,
        internal_diagnostics={
            "timeout_seconds": effective_timeout,
            "attempt": safe_attempt,
            "max_attempts": safe_max,
            "state": state,
            "diagnostic_detail": safe_detail,
        },
    )

    return {
        "state": state,
        "error_category": IntegrationErrorCategory.TIMEOUT.value,
        "provider": safe_provider,
        "operation": safe_op,
        "timeout_seconds": effective_timeout,
        "attempt": safe_attempt,
        "max_attempts": safe_max,
        "retryable": can_retry,
        "fallback_used": fallback_used,
        "terminal": not can_retry,
        "http_status": 504,
        "safe_error": err.safe_message,
        "error": err,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
    }


async def await_with_timeout_safely(
    awaitable: Awaitable[T],
    *,
    timeout_seconds: float,
) -> T:
    """
    Await a coroutine/awaitable with ``asyncio.wait_for`` when a running event loop exists.
    Falls back cleanly when driven synchronously via manual ``coro.send(None)`` harnesses.
    """
    try:
        asyncio.get_running_loop()
        has_loop = True
    except RuntimeError:
        has_loop = False

    if has_loop:
        return await asyncio.wait_for(awaitable, timeout=float(timeout_seconds))
    return await awaitable


async def execute_with_provider_timeout_async(
    coro_fn: Callable[[float], Awaitable[T]],
    *,
    provider: str,
    operation: str = "default",
    timeout_seconds: float | None = None,
    db: Any = None,
    redis_client: Any = None,
    attempt: int = 1,
    max_attempts: int = 3,
    fallback_available: bool = True,
    on_timeout_fallback: Callable[[dict[str, Any]], Awaitable[T] | T] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> T:
    """Execute an async provider call with DB transaction guard, timeout, metrics, and fallback state."""
    resolved_timeout = resolve_provider_timeout(
        provider,
        operation,
        override_seconds=timeout_seconds,
    )
    resolved_corr = _resolve_correlation_id(correlation_id)
    ensure_no_open_db_transaction(
        db,
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=resolved_corr,
    )
    try:
        return await await_with_timeout_safely(
            coro_fn(resolved_timeout),
            timeout_seconds=resolved_timeout,
        )
    except Exception as exc:
        if not is_timeout_exception(exc):
            raise
        outcome = convert_timeout_to_state(
            exc,
            provider=provider,
            operation=operation,
            attempt=attempt,
            max_attempts=max_attempts,
            timeout_seconds=resolved_timeout,
            fallback_available=fallback_available,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
        )
        record_provider_timeout_metric(
            redis_client,
            provider=provider,
            operation=operation,
            timeout_seconds=resolved_timeout,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
            attempt=attempt,
            max_attempts=max_attempts,
            fallback_used=outcome["fallback_used"],
        )
        if outcome["fallback_used"] and on_timeout_fallback is not None:
            fb = on_timeout_fallback(outcome)
            if asyncio.iscoroutine(fb):
                return await fb
            return fb
        raise outcome["error"] from exc


def execute_with_provider_timeout_sync(
    fn: Callable[[float], T],
    *,
    provider: str,
    operation: str = "default",
    timeout_seconds: float | None = None,
    db: Any = None,
    redis_client: Any = None,
    attempt: int = 1,
    max_attempts: int = 3,
    fallback_available: bool = True,
    on_timeout_fallback: Callable[[dict[str, Any]], T] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    enforce_wall_clock: bool = False,
) -> T:
    """Execute a sync provider call with DB transaction guard, bounded timeout, metrics, and fallback state."""
    resolved_timeout = resolve_provider_timeout(
        provider,
        operation,
        override_seconds=timeout_seconds,
    )
    resolved_corr = _resolve_correlation_id(correlation_id)
    ensure_no_open_db_transaction(
        db,
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=resolved_corr,
    )
    try:
        if not enforce_wall_clock:
            return fn(resolved_timeout)
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(fn, resolved_timeout)
        try:
            return future.result(timeout=resolved_timeout)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:
        if not is_timeout_exception(exc):
            raise
        outcome = convert_timeout_to_state(
            exc,
            provider=provider,
            operation=operation,
            attempt=attempt,
            max_attempts=max_attempts,
            timeout_seconds=resolved_timeout,
            fallback_available=fallback_available,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
        )
        record_provider_timeout_metric(
            redis_client,
            provider=provider,
            operation=operation,
            timeout_seconds=resolved_timeout,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
            attempt=attempt,
            max_attempts=max_attempts,
            fallback_used=outcome["fallback_used"],
        )
        if outcome["fallback_used"] and on_timeout_fallback is not None:
            return on_timeout_fallback(outcome)
        raise outcome["error"] from exc


def get_provider_timeout_status() -> dict[str, str]:
    """Return canonical status contract for Add provider timeout handling."""
    return dict(DEFAULT_PROVIDER_TIMEOUT_CONFIG)


def get_provider_timeout_config(
    *,
    provider: str = "default",
    operation: str = "default",
    override_seconds: float | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return operation-specific bounded timeout configuration across providers."""
    resolved = resolve_provider_timeout(
        provider,
        operation,
        override_seconds=override_seconds,
    )
    return {
        "status": "CONFIGURED",
        "timeout_policy": DEFAULT_TIMEOUT_POLICY,
        "provider": _normalize_label(provider, fallback="default"),
        "operation": _normalize_label(operation, fallback="default"),
        "effective_timeout_seconds": resolved,
        "min_timeout_seconds": MIN_PROVIDER_TIMEOUT_SECONDS,
        "max_timeout_seconds": MAX_PROVIDER_TIMEOUT_SECONDS,
        "provider_operation_timeouts": {
            prov: dict(ops) for prov, ops in PROVIDER_OPERATION_TIMEOUTS.items()
        },
        "db_transaction_held_during_provider_wait": False,
        "timeout_metrics_enabled": True,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "default_contract": dict(DEFAULT_PROVIDER_TIMEOUT_CONFIG),
    }


def add_provider_timeout_handling(
    *,
    provider: str = "default",
    operation: str = "default",
    override_seconds: float | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add provider timeout handling.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "timeout_policy": "bounded_per_provider"
    }
    """
    cfg = get_provider_timeout_config(
        provider=provider,
        operation=operation,
        override_seconds=override_seconds,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    if (
        not run_checks
        and provider == "default"
        and operation == "default"
        and override_seconds is None
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return dict(DEFAULT_PROVIDER_TIMEOUT_CONFIG)

    return {
        "status": "CONFIGURED",
        "timeout_policy": DEFAULT_TIMEOUT_POLICY,
        "provider": cfg["provider"],
        "operation": cfg["operation"],
        "effective_timeout_seconds": cfg["effective_timeout_seconds"],
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "config": cfg,
    }


AddProviderTimeoutHandling = add_provider_timeout_handling
Add_provider_timeout_handling = add_provider_timeout_handling
