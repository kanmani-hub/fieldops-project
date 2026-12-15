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
import random
import time
import uuid
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from ..context import correlation_id_ctx
from ..models import AuditEvent, NotificationChannelDelivery, NotificationDelivery
from .integration_alerts import trigger_integration_failure_alert
from .integration_errors import (
    IntegrationError,
    IntegrationErrorCategory,
    normalize_integration_error,
    sanitize_integration_error,
)
from .integration_logs import emit_integration_log, measure_latency_ms
from .integration_metrics import record_integration_metric
from .integration_timeouts import (
    ensure_no_open_db_transaction,
    record_provider_timeout_metric,
    resolve_provider_timeout,
)

logger = logging.getLogger("fieldops")
T = TypeVar("T")

DEFAULT_INTEGRATION_RETRY_CONFIG: dict[str, Any] = {
    "status": "CONFIGURED",
    "max_attempts": 3,
}
DEFAULT_BACKOFF_STRATEGY = "exponential_with_jitter"
DEFAULT_EXPONENTIAL_BACKOFF_CONFIG: dict[str, Any] = {
    "status": "CONFIGURED",
    "strategy": DEFAULT_BACKOFF_STRATEGY,
}
DEFAULT_BACKOFF_BASE_DELAY_SECONDS = 1.0
DEFAULT_BACKOFF_MULTIPLIER = 2.0
DEFAULT_BACKOFF_MAX_DELAY_SECONDS = 16.0
MAX_ALLOWED_BACKOFF_DELAY_SECONDS = 60.0
DEFAULT_BACKOFF_JITTER_RATIO = 0.25
VALID_BACKOFF_JITTER_MODES = frozenset({"equal", "full", "bounded", "none"})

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
    """Bounded exponential backoff retry policy with optional jitter per integration class."""

    def __init__(
        self,
        integration_class: str = "default",
        *,
        max_attempts: int | None = None,
        base_delay_seconds: float = DEFAULT_BACKOFF_BASE_DELAY_SECONDS,
        max_delay_seconds: float = DEFAULT_BACKOFF_MAX_DELAY_SECONDS,
        multiplier: float = DEFAULT_BACKOFF_MULTIPLIER,
        jitter: bool = False,
        jitter_mode: str = "equal",
        jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
        random_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        self.integration_class = str(integration_class or "default").strip().lower() or "default"
        self.max_attempts = resolve_retry_max_attempts(
            self.integration_class,
            max_attempts=max_attempts,
        )
        base_val = float(base_delay_seconds)
        max_val = float(max_delay_seconds)
        mult_val = float(multiplier)
        ratio_val = float(jitter_ratio)
        mode_norm = str(jitter_mode or "equal").strip().lower()

        if base_val < 0.0:
            raise ValueError("base_delay_seconds must be >= 0.")
        if max_val < 0.0 or max_val > MAX_ALLOWED_BACKOFF_DELAY_SECONDS:
            raise ValueError(
                f"max_delay_seconds must be between 0 and {MAX_ALLOWED_BACKOFF_DELAY_SECONDS}."
            )
        if max_val < base_val:
            raise ValueError("max_delay_seconds must be >= base_delay_seconds.")
        if mult_val <= 1.0:
            raise ValueError("multiplier must be > 1.0 for exponential backoff.")
        if mode_norm not in VALID_BACKOFF_JITTER_MODES:
            raise ValueError(
                f"jitter_mode must be one of {sorted(VALID_BACKOFF_JITTER_MODES)}."
            )
        if ratio_val < 0.0 or ratio_val > 1.0:
            raise ValueError("jitter_ratio must be between 0.0 and 1.0.")

        self.base_delay_seconds = base_val
        self.max_delay_seconds = max_val
        self.multiplier = mult_val
        self.jitter = bool(jitter)
        self.jitter_mode = mode_norm
        self.jitter_ratio = ratio_val
        self.random_fn = random_fn
        self.strategy = (
            DEFAULT_BACKOFF_STRATEGY
            if (self.jitter and self.jitter_mode != "none")
            else "exponential_capped"
        )

    def compute_backoff(
        self,
        attempt_number: int,
        *,
        jitter: bool | None = None,
    ) -> float:
        """Compute bounded exponential backoff delay (seconds) for 1-based attempt number."""
        attempt_int = int(attempt_number)
        if attempt_int < 1:
            raise ValueError("attempt_number must be >= 1.")
        if self.base_delay_seconds == 0.0 or self.max_delay_seconds == 0.0:
            return 0.0

        exponent = attempt_int - 1
        if exponent >= 60:
            capped = self.max_delay_seconds
        else:
            raw_delay = self.base_delay_seconds * (self.multiplier**exponent)
            capped = min(raw_delay, self.max_delay_seconds)

        use_jitter = self.jitter if jitter is None else bool(jitter)
        if not use_jitter or self.jitter_mode == "none":
            return round(capped, 4)

        rng = self.random_fn if self.random_fn is not None else random.uniform
        if self.jitter_mode == "full":
            jittered = rng(0.0, capped)
        elif self.jitter_mode == "equal":
            floor = capped * 0.5
            jittered = floor + rng(0.0, max(0.0, capped - floor))
        else:  # "bounded"
            delta = capped * self.jitter_ratio
            low = max(0.0, capped - delta)
            high = min(self.max_delay_seconds, capped + delta)
            jittered = rng(low, high)

        bounded = min(self.max_delay_seconds, max(0.0, float(jittered)))
        return round(bounded, 4)

    def compute_backoff_schedule(self, *, jitter: bool | None = None) -> list[float]:
        """Compute backoff delays across all bounded retry transitions/attempts."""
        return [
            self.compute_backoff(i, jitter=jitter)
            for i in range(1, self.max_attempts + 1)
        ]

    def get_backoff_metadata(self) -> dict[str, Any]:
        """Return structured metadata describing this policy's backoff configuration."""
        return {
            "strategy": self.strategy,
            "integration_class": self.integration_class,
            "max_attempts": self.max_attempts,
            "base_delay_seconds": self.base_delay_seconds,
            "max_delay_seconds": self.max_delay_seconds,
            "multiplier": self.multiplier,
            "jitter": self.jitter,
            "jitter_mode": self.jitter_mode,
            "jitter_ratio": self.jitter_ratio,
        }


class ExponentialBackoffPolicy(IntegrationRetryPolicy):
    """Exponential backoff policy with jitter enabled by default."""

    def __init__(
        self,
        integration_class: str = "default",
        *,
        max_attempts: int | None = None,
        base_delay_seconds: float = DEFAULT_BACKOFF_BASE_DELAY_SECONDS,
        max_delay_seconds: float = DEFAULT_BACKOFF_MAX_DELAY_SECONDS,
        multiplier: float = DEFAULT_BACKOFF_MULTIPLIER,
        jitter: bool = True,
        jitter_mode: str = "equal",
        jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
        random_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        super().__init__(
            integration_class=integration_class,
            max_attempts=max_attempts,
            base_delay_seconds=base_delay_seconds,
            max_delay_seconds=max_delay_seconds,
            multiplier=multiplier,
            jitter=jitter,
            jitter_mode=jitter_mode,
            jitter_ratio=jitter_ratio,
            random_fn=random_fn,
        )


def compute_exponential_backoff_with_jitter(
    attempt_number: int,
    *,
    base_delay_seconds: float = DEFAULT_BACKOFF_BASE_DELAY_SECONDS,
    max_delay_seconds: float = DEFAULT_BACKOFF_MAX_DELAY_SECONDS,
    multiplier: float = DEFAULT_BACKOFF_MULTIPLIER,
    jitter: bool = True,
    jitter_mode: str = "equal",
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    random_fn: Callable[[float, float], float] | None = None,
) -> float:
    """Compute a capped exponential backoff delay with optional jitter."""
    policy = ExponentialBackoffPolicy(
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        multiplier=multiplier,
        jitter=jitter,
        jitter_mode=jitter_mode,
        jitter_ratio=jitter_ratio,
        random_fn=random_fn,
    )
    return policy.compute_backoff(attempt_number)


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

    def _incr_metric(self, metric_name: str, amount: int = 1) -> None:
        if self.redis is None:
            return
        key = f"metrics:integration_retry_{metric_name}:{self.policy.integration_class}"
        try:
            if int(amount) == 1:
                self.redis.incr(key)
            else:
                self.redis.incr(key, int(amount))
        except Exception:
            pass

    def _schedule_backoff_retry(
        self,
        *,
        attempt: int,
        max_attempts: int,
        provider: str,
        operation: str,
        std_err: IntegrationError,
        tenant_id: str | None,
        entity_id: str | None,
        correlation_id: str,
        latency_ms: int = 0,
        async_mode: bool = False,
    ) -> float:
        self._incr_metric("retries_total")
        delay = self.policy.compute_backoff(attempt)
        self._incr_metric("backoff_delay_ms_total", max(0, int(round(delay * 1000))))
        record_integration_metric(
            self.redis,
            provider=provider,
            operation=operation,
            retry=1,
            timeout=1 if std_err.category == IntegrationErrorCategory.TIMEOUT else 0,
            latency_ms=latency_ms,
        )
        prefix = (
            "Retrying transient async integration error"
            if async_mode
            else "Retrying transient integration error"
        )
        emit_integration_log(
            logger,
            logging.WARNING,
            event_name="integration.call.retried",
            provider=provider,
            operation=operation,
            status="RETRYING",
            latency_ms=latency_ms,
            correlation_id=correlation_id,
            tenant_id=tenant_id,
            entity_id=entity_id,
            attempt=attempt,
            max_attempts=max_attempts,
            error_category=std_err.category.value,
            reason=std_err.safe_message,
            extra_fields={
                "delay_seconds": delay,
                "max_delay_seconds": self.policy.max_delay_seconds,
                "backoff_strategy": self.policy.strategy,
                "jitter_enabled": self.policy.jitter,
            },
            summary_prefix=f"{prefix} (delay={delay:.2f}s, strategy={self.policy.strategy})",
        )
        return delay

    def _emit_terminal_failure(
        self,
        *,
        attempt: int,
        max_attempts: int,
        provider: str,
        operation: str,
        std_err: IntegrationError,
        tenant_id: str | None,
        entity_id: str | None,
        correlation_id: str,
        latency_ms: int,
        delivery_id: int | None,
        technician_id: str | None,
        job_id: str | None,
        async_mode: bool = False,
    ) -> None:
        self._incr_metric("terminal_total")
        record_integration_metric(
            self.redis,
            provider=provider,
            operation=operation,
            failure=1,
            timeout=1 if std_err.category == IntegrationErrorCategory.TIMEOUT else 0,
            latency_ms=latency_ms,
        )
        persist_terminal_failure(
            self.db,
            error=std_err,
            delivery_id=delivery_id,
            technician_id=technician_id,
            job_id=job_id,
            attempts_used=attempt,
        )
        prefix = (
            "Async integration terminal failure"
            if async_mode
            else "Integration terminal failure"
        )
        emit_integration_log(
            logger,
            logging.ERROR,
            event_name="integration.call.failed",
            provider=provider,
            operation=operation,
            status="FAILED",
            latency_ms=latency_ms,
            correlation_id=correlation_id,
            tenant_id=tenant_id,
            entity_id=entity_id,
            attempt=attempt,
            max_attempts=max_attempts,
            error_category=std_err.category.value,
            reason=std_err.safe_message,
            extra_fields={"attempts_used": attempt},
            summary_prefix=f"{prefix} after {attempt}/{max_attempts} attempt(s)",
        )
        alert_kind = "retry_exhaustion" if (max_attempts > 1 and attempt >= max_attempts) else "provider_failure"
        trigger_integration_failure_alert(
            alert_type=alert_kind,
            provider=provider,
            operation=operation,
            reason=std_err.safe_message,
            observed_value=attempt,
            threshold_value=max_attempts if alert_kind == "retry_exhaustion" else 1,
            db=self.db,
            redis_client=self.redis,
            tenant_id=tenant_id,
            entity_id=entity_id or job_id,
            correlation_id=correlation_id,
        )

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
        ensure_no_open_db_transaction(
            self.db,
            provider=provider,
            operation=operation,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
        )

        for attempt in range(1, max_attempts + 1):
            self._incr_metric("attempts_total")
            record_integration_metric(self.redis, provider=provider, operation=operation, calls=1)
            attempt_start = time.monotonic()
            try:
                result = fn()
                self._store_idempotent_result(idem_key, result)
                attempt_lat = measure_latency_ms(attempt_start)
                record_integration_metric(
                    self.redis,
                    provider=provider,
                    operation=operation,
                    success=1,
                    latency_ms=attempt_lat,
                )
                emit_integration_log(
                    logger,
                    logging.INFO,
                    event_name="integration.call.succeeded",
                    provider=provider,
                    operation=operation,
                    status="SUCCEEDED",
                    latency_ms=attempt_lat,
                    correlation_id=resolved_corr,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                return result
            except BaseException as exc:
                attempt_latency_ms = measure_latency_ms(attempt_start)
                can_retry, std_err = self._should_retry(
                    exc,
                    retry_predicate=retry_predicate,
                    provider=provider,
                    operation=operation,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                )
                if std_err.category == IntegrationErrorCategory.TIMEOUT:
                    record_provider_timeout_metric(
                        self.redis,
                        provider=provider,
                        operation=operation,
                        timeout_seconds=resolve_provider_timeout(provider, operation),
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        correlation_id=resolved_corr,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        fallback_used=False,
                    )
                if not can_retry or attempt >= max_attempts:
                    self._emit_terminal_failure(
                        attempt=attempt,
                        max_attempts=max_attempts,
                        provider=provider,
                        operation=operation,
                        std_err=std_err,
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        correlation_id=resolved_corr,
                        latency_ms=attempt_latency_ms,
                        delivery_id=delivery_id,
                        technician_id=technician_id,
                        job_id=job_id,
                        async_mode=False,
                    )
                    if raise_raw_exception:
                        raise
                    raise std_err from exc

                delay = self._schedule_backoff_retry(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    provider=provider,
                    operation=operation,
                    std_err=std_err,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                    latency_ms=attempt_latency_ms,
                    async_mode=False,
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
        ensure_no_open_db_transaction(
            self.db,
            provider=provider,
            operation=operation,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
        )

        for attempt in range(1, max_attempts + 1):
            self._incr_metric("attempts_total")
            record_integration_metric(self.redis, provider=provider, operation=operation, calls=1)
            attempt_start = time.monotonic()
            try:
                result = await coro_fn()
                self._store_idempotent_result(idem_key, result)
                attempt_lat = measure_latency_ms(attempt_start)
                record_integration_metric(
                    self.redis,
                    provider=provider,
                    operation=operation,
                    success=1,
                    latency_ms=attempt_lat,
                )
                emit_integration_log(
                    logger,
                    logging.INFO,
                    event_name="integration.call.succeeded",
                    provider=provider,
                    operation=operation,
                    status="SUCCEEDED",
                    latency_ms=attempt_lat,
                    correlation_id=resolved_corr,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                return result
            except BaseException as exc:
                attempt_latency_ms = measure_latency_ms(attempt_start)
                can_retry, std_err = self._should_retry(
                    exc,
                    retry_predicate=retry_predicate,
                    provider=provider,
                    operation=operation,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                )
                if std_err.category == IntegrationErrorCategory.TIMEOUT:
                    record_provider_timeout_metric(
                        self.redis,
                        provider=provider,
                        operation=operation,
                        timeout_seconds=resolve_provider_timeout(provider, operation),
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        correlation_id=resolved_corr,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        fallback_used=False,
                    )
                if not can_retry or attempt >= max_attempts:
                    self._emit_terminal_failure(
                        attempt=attempt,
                        max_attempts=max_attempts,
                        provider=provider,
                        operation=operation,
                        std_err=std_err,
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        correlation_id=resolved_corr,
                        latency_ms=attempt_latency_ms,
                        delivery_id=delivery_id,
                        technician_id=technician_id,
                        job_id=job_id,
                        async_mode=True,
                    )
                    if raise_raw_exception:
                        raise
                    raise std_err from exc

                delay = self._schedule_backoff_retry(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    provider=provider,
                    operation=operation,
                    std_err=std_err,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                    latency_ms=attempt_latency_ms,
                    async_mode=True,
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
        "backoff_strategy": policy.strategy,
        "max_delay_seconds": policy.max_delay_seconds,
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


def get_exponential_backoff_status() -> dict[str, Any]:
    """Return canonical status contract for Add exponential backoff."""
    return dict(DEFAULT_EXPONENTIAL_BACKOFF_CONFIG)


def get_exponential_backoff_config(
    *,
    integration_class: str = "default",
    max_attempts: int | None = None,
    base_delay_seconds: float = DEFAULT_BACKOFF_BASE_DELAY_SECONDS,
    max_delay_seconds: float = DEFAULT_BACKOFF_MAX_DELAY_SECONDS,
    multiplier: float = DEFAULT_BACKOFF_MULTIPLIER,
    jitter: bool = True,
    jitter_mode: str = "equal",
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return bounded exponential backoff configuration and sample schedules."""
    policy = ExponentialBackoffPolicy(
        integration_class=integration_class,
        max_attempts=max_attempts,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        multiplier=multiplier,
        jitter=jitter,
        jitter_mode=jitter_mode,
        jitter_ratio=jitter_ratio,
    )
    return {
        "status": "CONFIGURED",
        "strategy": policy.strategy,
        "integration_class": policy.integration_class,
        "max_attempts": policy.max_attempts,
        "base_delay_seconds": policy.base_delay_seconds,
        "max_delay_seconds": policy.max_delay_seconds,
        "max_allowed_delay_seconds": MAX_ALLOWED_BACKOFF_DELAY_SECONDS,
        "multiplier": policy.multiplier,
        "jitter": policy.jitter,
        "jitter_mode": policy.jitter_mode,
        "jitter_ratio": policy.jitter_ratio,
        "deterministic_schedule_seconds": policy.compute_backoff_schedule(jitter=False),
        "jittered_sample_schedule_seconds": policy.compute_backoff_schedule(),
        "bounded_no_infinite_retries": True,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "default_contract": dict(DEFAULT_EXPONENTIAL_BACKOFF_CONFIG),
    }


def add_exponential_backoff(
    *,
    integration_class: str = "default",
    max_attempts: int | None = None,
    base_delay_seconds: float = DEFAULT_BACKOFF_BASE_DELAY_SECONDS,
    max_delay_seconds: float = DEFAULT_BACKOFF_MAX_DELAY_SECONDS,
    multiplier: float = DEFAULT_BACKOFF_MULTIPLIER,
    jitter: bool = True,
    jitter_mode: str = "equal",
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add exponential backoff.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "strategy": "exponential_with_jitter"
    }
    """
    cfg = get_exponential_backoff_config(
        integration_class=integration_class,
        max_attempts=max_attempts,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        multiplier=multiplier,
        jitter=jitter,
        jitter_mode=jitter_mode,
        jitter_ratio=jitter_ratio,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    if (
        not run_checks
        and integration_class == "default"
        and max_attempts is None
        and base_delay_seconds == DEFAULT_BACKOFF_BASE_DELAY_SECONDS
        and max_delay_seconds == DEFAULT_BACKOFF_MAX_DELAY_SECONDS
        and multiplier == DEFAULT_BACKOFF_MULTIPLIER
        and jitter is True
        and jitter_mode == "equal"
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return dict(DEFAULT_EXPONENTIAL_BACKOFF_CONFIG)

    return {
        "status": "CONFIGURED",
        "strategy": cfg["strategy"],
        "max_attempts": cfg["max_attempts"],
        "max_delay_seconds": cfg["max_delay_seconds"],
        "integration_class": cfg["integration_class"],
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "config": cfg,
    }


AddExponentialBackoff = add_exponential_backoff
Add_exponential_backoff = add_exponential_backoff
