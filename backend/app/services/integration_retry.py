"""
Reusable Bounded Retry Mechanism for Third-Party Integrations.

Enforces:
- Retry ONLY retryable errors (classified via IntegrationErrorCategory / IntegrationError)
- Per-integration-class bounded max_attempts (default 3)
- Idempotency check before repeating side effects
- Durable terminal failure persistence (PostgreSQL/SQLAlchemy NotificationDelivery / AuditEvent)
- Sanitized observability metrics and structured logging (tenant_id, entity_id, correlation_id)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
import json
import logging
import time
import uuid
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from ..context import correlation_id_ctx
from ..models import AuditEvent, NotificationChannelDelivery, NotificationDelivery
from .integration_errors import (
    IntegrationError,
    IntegrationErrorCategory,
    normalize_integration_error,
    sanitize_integration_error,
)

logger = logging.getLogger("fieldops")
T = TypeVar("T")

DEFAULT_INTEGRATION_RETRY_CONFIG: dict[str, Any] = {
    "status": "CONFIGURED",
    "max_attempts": 3,
}

MAX_ALLOWED_INTEGRATION_ATTEMPTS = 5
DEFAULT_CLASS_MAX_ATTEMPTS: dict[str, int] = {
    "push": 3,
    "fcm": 3,
    "expo": 3,
    "sms": 3,
    "twilio": 3,
    "email": 3,
    "sendgrid": 3,
    "smtp": 3,
    "maps": 3,
    "google_maps": 3,
    "ai_communication": 2,
    "default": 3,
}

RETRYABLE_INTEGRATION_CATEGORIES: frozenset[IntegrationErrorCategory] = frozenset(
    {
        IntegrationErrorCategory.TIMEOUT,
        IntegrationErrorCategory.RATE_LIMIT,
        IntegrationErrorCategory.NETWORK,
        IntegrationErrorCategory.PROVIDER,
    }
)


def resolve_retry_max_attempts(
    integration_class: str = "default",
    *,
    max_attempts: int | None = None,
) -> int:
    """Resolve and clamp max attempts for an integration class."""
    cls_norm = str(integration_class or "default").strip().lower() or "default"
    default_attempts = DEFAULT_CLASS_MAX_ATTEMPTS.get(cls_norm, 3)
    raw = default_attempts if max_attempts is None else int(max_attempts)
    if raw < 1 or raw > MAX_ALLOWED_INTEGRATION_ATTEMPTS:
        raise ValueError(
            f"max_attempts must be between 1 and {MAX_ALLOWED_INTEGRATION_ATTEMPTS}."
        )
    return raw


class IntegrationRetryPolicy:
    """Bounded exponential backoff retry policy per integration class."""

    def __init__(
        self,
        integration_class: str = "default",
        *,
        max_attempts: int | None = None,
        base_delay_seconds: float = 1.0,
        max_delay_seconds: float = 16.0,
    ) -> None:
        self.integration_class = str(integration_class or "default").strip().lower() or "default"
        self.max_attempts = resolve_retry_max_attempts(
            self.integration_class,
            max_attempts=max_attempts,
        )
        self.base_delay_seconds = max(0.0, float(base_delay_seconds))
        self.max_delay_seconds = max(self.base_delay_seconds, float(max_delay_seconds))

    def compute_backoff(self, attempt_number: int) -> float:
        """Compute exponential backoff delay (seconds) for 1-based attempt number."""
        exponent = max(0, int(attempt_number) - 1)
        delay = self.base_delay_seconds * (2**exponent)
        return round(min(delay, self.max_delay_seconds), 4)


def persist_terminal_failure(
    db: Session | None,
    *,
    error: IntegrationError,
    delivery_id: int | None = None,
    technician_id: str | None = None,
    job_id: str | None = None,
    attempts_used: int = 1,
) -> dict[str, bool]:
    """
    Persist durable terminal failure state in PostgreSQL/SQLAlchemy without corrupting
    or rolling back unrelated authoritative operational state.
    """
    recorded_delivery = False
    recorded_audit = False
    if db is None:
        return {"recorded_delivery": False, "recorded_audit": False}

    safe_reason = sanitize_integration_error(
        error.internal_diagnostics.get("diagnostic_detail") or error.safe_message,
        fallback=error.safe_message,
    )
    norm_tenant = error.tenant_id

    if delivery_id is not None and norm_tenant:
        try:
            push_row = (
                db.query(NotificationDelivery)
                .filter(
                    NotificationDelivery.id == int(delivery_id),
                    NotificationDelivery.tenant_id == norm_tenant,
                )
                .first()
            )
            if push_row is not None:
                push_row.status = "failed"
                push_row.error_message = safe_reason[:500]
                recorded_delivery = True

            chan_row = (
                db.query(NotificationChannelDelivery)
                .filter(NotificationChannelDelivery.id == int(delivery_id))
                .first()
            )
            if chan_row is not None:
                chan_row.status = "failed"
                chan_row.error_message = safe_reason[:500]
                recorded_delivery = True

            if recorded_delivery:
                db.commit()
        except Exception as db_exc:
            logger.warning(
                "Terminal failure delivery record update skipped cleanly: %s",
                type(db_exc).__name__,
                extra={
                    "provider": error.provider,
                    "operation": error.operation,
                    "tenant_id": norm_tenant,
                    "entity_id": error.entity_id,
                    "correlation_id": error.correlation_id,
                },
            )

    if norm_tenant:
        try:
            audit = AuditEvent(
                tech_id=str(technician_id)[:36] if technician_id else None,
                tenant_id=norm_tenant,
                event_type="INTEGRATION_TERMINAL_FAILURE",
                old_status=None,
                new_status="TERMINAL_FAILED",
                reason=safe_reason[:500],
                job_id=str(job_id)[:36] if job_id is not None else (error.entity_id[:36] if error.entity_id else None),
                actor_id="system",
                details={
                    "provider": error.provider,
                    "operation": error.operation,
                    "error_category": error.category.value,
                    "attempts_used": int(attempts_used),
                    "retryable": False,
                    "terminal": True,
                },
                timestamp=datetime.now(timezone.utc),
                correlation_id=error.correlation_id[:36],
            )
            db.add(audit)
            db.commit()
            recorded_audit = True
        except Exception as audit_exc:
            logger.warning(
                "Terminal failure audit persistence skipped cleanly: %s",
                type(audit_exc).__name__,
                extra={
                    "provider": error.provider,
                    "operation": error.operation,
                    "tenant_id": norm_tenant,
                    "entity_id": error.entity_id,
                    "correlation_id": error.correlation_id,
                },
            )

    return {"recorded_delivery": recorded_delivery, "recorded_audit": recorded_audit}


class IntegrationRetryExecutor:
    """Reusable bounded retry & idempotency boundary for sync/async third-party operations."""

    def __init__(
        self,
        policy: IntegrationRetryPolicy | None = None,
        *,
        db: Session | None = None,
        redis_client: Any = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.policy = policy if policy is not None else IntegrationRetryPolicy()
        self.db = db
        self.redis = redis_client
        self.sleep_fn = sleep_fn

    def _idem_redis_key(self, tenant_id: str | None, idempotency_key: str | None) -> str | None:
        if not idempotency_key or not str(idempotency_key).strip():
            return None
        scope_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else "global"
        return f"integration_retry:idem:{scope_tenant}:{self.policy.integration_class}:{str(idempotency_key).strip()}"

    def _check_idempotent_replay(self, idem_key: str | None) -> Any | None:
        if not idem_key or self.redis is None:
            return None
        try:
            raw = self.redis.get(idem_key)
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("completed"):
                result = parsed.get("result")
                if isinstance(result, dict):
                    return {**result, "duplicate": True, "idempotent_replay": True}
                return {"result": result, "duplicate": True, "idempotent_replay": True}
        except Exception:
            return None
        return None

    def _store_idempotent_result(self, idem_key: str | None, result: Any) -> None:
        if not idem_key or self.redis is None:
            return
        try:
            payload = json.dumps({"completed": True, "result": result}, default=str)
            if hasattr(self.redis, "setex"):
                self.redis.setex(idem_key, 86400, payload)
            else:
                self.redis.set(idem_key, payload, ex=86400)
        except Exception:
            pass

    def _incr_metric(self, metric_name: str) -> None:
        if self.redis is None:
            return
        try:
            self.redis.incr(f"metrics:integration_retry_{metric_name}:{self.policy.integration_class}")
        except Exception:
            pass

    def _should_retry(
        self,
        exc: BaseException,
        *,
        retry_predicate: Callable[[BaseException], bool] | None,
        provider: str,
        operation: str,
        tenant_id: str | None,
        entity_id: str | None,
        correlation_id: str,
    ) -> tuple[bool, IntegrationError]:
        std_err = normalize_integration_error(
            exc,
            provider=provider,
            operation=operation,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        if retry_predicate is not None:
            return bool(retry_predicate(exc)), std_err
        return bool(std_err.retryable and std_err.category in RETRYABLE_INTEGRATION_CATEGORIES), std_err

    def execute_sync(
        self,
        fn: Callable[[], T],
        *,
        provider: str = "unknown",
        operation: str = "execute",
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        delivery_id: int | None = None,
        technician_id: str | None = None,
        job_id: str | None = None,
        retry_predicate: Callable[[BaseException], bool] | None = None,
        raise_raw_exception: bool = False,
    ) -> T:
        """Execute a synchronous integration call with bounded retries, idempotency, and terminal persistence."""
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (correlation_id_ctx.get() or str(uuid.uuid4()))
        )
        idem_key = self._idem_redis_key(tenant_id, idempotency_key)
        replay = self._check_idempotent_replay(idem_key)
        if replay is not None:
            self._incr_metric("idempotent_replays_total")
            return replay

        sleep_impl = self.sleep_fn if self.sleep_fn is not None else time.sleep
        max_attempts = self.policy.max_attempts

        for attempt in range(1, max_attempts + 1):
            self._incr_metric("attempts_total")
            try:
                result = fn()
                self._store_idempotent_result(idem_key, result)
                return result
            except BaseException as exc:
                can_retry, std_err = self._should_retry(
                    exc,
                    retry_predicate=retry_predicate,
                    provider=provider,
                    operation=operation,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                )
                if not can_retry or attempt >= max_attempts:
                    self._incr_metric("terminal_total")
                    persist_terminal_failure(
                        self.db,
                        error=std_err,
                        delivery_id=delivery_id,
                        technician_id=technician_id,
                        job_id=job_id,
                        attempts_used=attempt,
                    )
                    logger.error(
                        "Integration terminal failure after %s/%s attempt(s): provider=%s category=%s",
                        attempt,
                        max_attempts,
                        provider,
                        std_err.category.value,
                        extra={
                            "provider": provider,
                            "operation": operation,
                            "error_category": std_err.category.value,
                            "attempts_used": attempt,
                            "tenant_id": tenant_id,
                            "entity_id": entity_id,
                            "correlation_id": resolved_corr,
                        },
                    )
                    if raise_raw_exception:
                        raise
                    raise std_err from exc

                self._incr_metric("retries_total")
                delay = self.policy.compute_backoff(attempt)
                logger.warning(
                    "Retrying transient integration error: provider=%s category=%s attempt=%s/%s delay=%.2fs",
                    provider,
                    std_err.category.value,
                    attempt,
                    max_attempts,
                    delay,
                    extra={
                        "provider": provider,
                        "operation": operation,
                        "error_category": std_err.category.value,
                        "attempt": attempt,
                        "max_attempts": max_attempts,
                        "tenant_id": tenant_id,
                        "entity_id": entity_id,
                        "correlation_id": resolved_corr,
                    },
                )
                if delay > 0:
                    sleep_impl(delay)

        raise RuntimeError("Unreachable retry loop termination")

    async def execute_async(
        self,
        coro_fn: Callable[[], Awaitable[T]],
        *,
        provider: str = "unknown",
        operation: str = "execute",
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        delivery_id: int | None = None,
        technician_id: str | None = None,
        job_id: str | None = None,
        retry_predicate: Callable[[BaseException], bool] | None = None,
        raise_raw_exception: bool = False,
    ) -> T:
        """Execute an async integration call with bounded retries, idempotency, and terminal persistence."""
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (correlation_id_ctx.get() or str(uuid.uuid4()))
        )
        idem_key = self._idem_redis_key(tenant_id, idempotency_key)
        replay = self._check_idempotent_replay(idem_key)
        if replay is not None:
            self._incr_metric("idempotent_replays_total")
            return replay

        max_attempts = self.policy.max_attempts

        for attempt in range(1, max_attempts + 1):
            self._incr_metric("attempts_total")
            try:
                result = await coro_fn()
                self._store_idempotent_result(idem_key, result)
                return result
            except BaseException as exc:
                can_retry, std_err = self._should_retry(
                    exc,
                    retry_predicate=retry_predicate,
                    provider=provider,
                    operation=operation,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                )
                if not can_retry or attempt >= max_attempts:
                    self._incr_metric("terminal_total")
                    persist_terminal_failure(
                        self.db,
                        error=std_err,
                        delivery_id=delivery_id,
                        technician_id=technician_id,
                        job_id=job_id,
                        attempts_used=attempt,
                    )
                    logger.error(
                        "Async integration terminal failure after %s/%s attempt(s): provider=%s category=%s",
                        attempt,
                        max_attempts,
                        provider,
                        std_err.category.value,
                        extra={
                            "provider": provider,
                            "operation": operation,
                            "error_category": std_err.category.value,
                            "attempts_used": attempt,
                            "tenant_id": tenant_id,
                            "entity_id": entity_id,
                            "correlation_id": resolved_corr,
                        },
                    )
                    if raise_raw_exception:
                        raise
                    raise std_err from exc

                self._incr_metric("retries_total")
                delay = self.policy.compute_backoff(attempt)
                logger.warning(
                    "Retrying transient async integration error: provider=%s category=%s attempt=%s/%s delay=%.2fs",
                    provider,
                    std_err.category.value,
                    attempt,
                    max_attempts,
                    delay,
                    extra={
                        "provider": provider,
                        "operation": operation,
                        "error_category": std_err.category.value,
                        "attempt": attempt,
                        "max_attempts": max_attempts,
                        "tenant_id": tenant_id,
                        "entity_id": entity_id,
                        "correlation_id": resolved_corr,
                    },
                )
                if delay > 0:
                    if self.sleep_fn is not None:
                        res = self.sleep_fn(delay)
                        if asyncio.iscoroutine(res):
                            await res
                    else:
                        await asyncio.sleep(delay)

        raise RuntimeError("Unreachable async retry loop termination")


def get_integration_retry_status() -> dict[str, Any]:
    """Return canonical status contract for Add retry mechanism."""
    return dict(DEFAULT_INTEGRATION_RETRY_CONFIG)


def get_integration_retry_config(
    *,
    integration_class: str = "default",
    max_attempts: int | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return operational configuration and bounds for reusable integration retries."""
    resolved_attempts = resolve_retry_max_attempts(integration_class, max_attempts=max_attempts)
    policy = IntegrationRetryPolicy(integration_class, max_attempts=resolved_attempts)
    return {
        "status": "CONFIGURED",
        "max_attempts": resolved_attempts,
        "integration_class": policy.integration_class,
        "class_limits": dict(DEFAULT_CLASS_MAX_ATTEMPTS),
        "retryable_categories": sorted(c.value for c in RETRYABLE_INTEGRATION_CATEGORIES),
        "backoff_schedule_seconds": [
            policy.compute_backoff(i) for i in range(1, resolved_attempts + 1)
        ],
        "idempotency_enforced": True,
        "terminal_persistence": "POSTGRESQL",
        "tenant_id": tenant_id,
        "correlation_id": correlation_id,
        "default_contract": dict(DEFAULT_INTEGRATION_RETRY_CONFIG),
    }


def add_retry_mechanism(
    *,
    integration_class: str = "default",
    max_attempts: int | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add retry mechanism.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "max_attempts": 3
    }
    """
    if not run_checks and integration_class == "default" and max_attempts is None:
        return dict(DEFAULT_INTEGRATION_RETRY_CONFIG)

    cfg = get_integration_retry_config(
        integration_class=integration_class,
        max_attempts=max_attempts,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CONFIGURED",
        "max_attempts": cfg["max_attempts"],
        "integration_class": cfg["integration_class"],
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "config": cfg,
    }


AddRetryMechanism = add_retry_mechanism
Add_retry_mechanism = add_retry_mechanism
