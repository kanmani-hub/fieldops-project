"""
Actionable Integration Failure Alerting & Storm Suppression.

Monitors third-party integration metrics and provider events for:
- provider_failure (sustained failures, open circuit, or elevated timeout rates)
- quota_pressure (API rate-limit or quota exhaustion pressure)
- retry_exhaustion (bounded retries exhausted on upstream operations)

Guarantees:
- Configurable, validated thresholds per alert condition
- Alert storm prevention via per-tenant/provider/operation/type cooldown grouping
- Carries provider, operation, tenant_id, entity_id, and correlation_id safely
- Routes alerts through FieldOps operational notification paths (InAppNotification,
  AuditEvent, Redis Pub/Sub dispatch_events, and MetricsCollector) without secrets/PII
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
import logging
import math
import threading
import time
import uuid
from typing import Any

from sqlalchemy import inspect as sa_inspect

from ..context import correlation_id_ctx
from .integration_errors import sanitize_integration_error
from .integration_metrics import (
    get_integration_metrics_report,
    normalize_metric_operation,
    normalize_metric_provider,
)

logger = logging.getLogger("fieldops")

INTEGRATION_ALERT_TYPES: tuple[str, ...] = (
    "provider_failure",
    "quota_pressure",
    "retry_exhaustion",
)

DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG: dict[str, Any] = {
    "status": "ENABLED",
    "alert_types": list(INTEGRATION_ALERT_TYPES),
}

DEFAULT_ALERT_THRESHOLDS: dict[str, Any] = {
    "provider_failure_count": 3,
    "timeout_count": 3,
    "timeout_rate": 0.5,
    "min_calls_for_rate": 4,
    "quota_pressure_failures": 3,
    "retry_exhaustion_count": 1,
    "cooldown_seconds": 300,
}

_ALERT_SEVERITY_BY_TYPE: dict[str, str] = {
    "provider_failure": "WARNING",
    "quota_pressure": "CRITICAL",
    "retry_exhaustion": "CRITICAL",
}

_lock = threading.RLock()
_in_memory_cooldowns: dict[str, dict[str, Any]] = {}


def reset_integration_alerts() -> None:
    """Clear in-memory alert grouping state (for isolated unit tests)."""
    with _lock:
        _in_memory_cooldowns.clear()


def normalize_alert_type(alert_type: str) -> str:
    """Validate and normalize alert_type."""
    if not isinstance(alert_type, str) or not alert_type.strip():
        raise ValueError("alert_type must not be empty.")
    norm = alert_type.strip().lower().replace(" ", "_")
    if norm not in INTEGRATION_ALERT_TYPES:
        raise ValueError(
            f"Unsupported alert_type '{alert_type}'. Supported: {list(INTEGRATION_ALERT_TYPES)}"
        )
    return norm


def validate_alert_thresholds(thresholds: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge and strictly validate alert threshold configuration."""
    merged = dict(DEFAULT_ALERT_THRESHOLDS)
    if thresholds:
        for k, v in thresholds.items():
            if k in merged:
                merged[k] = v

    for int_key in (
        "provider_failure_count",
        "timeout_count",
        "min_calls_for_rate",
        "quota_pressure_failures",
        "retry_exhaustion_count",
    ):
        try:
            val = int(merged[int_key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{int_key} must be an integer >= 1.") from exc
        if val < 1:
            raise ValueError(f"{int_key} must be >= 1.")
        merged[int_key] = val

    try:
        cooldown_val = int(merged["cooldown_seconds"])
    except (TypeError, ValueError) as exc:
        raise ValueError("cooldown_seconds must be an integer >= 0.") from exc
    if cooldown_val < 0 or cooldown_val > 86400:
        raise ValueError("cooldown_seconds must be between 0 and 86400.")
    merged["cooldown_seconds"] = cooldown_val

    try:
        rate_val = float(merged["timeout_rate"])
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout_rate must be a valid finite float in (0.0, 1.0].") from exc
    if not math.isfinite(rate_val) or rate_val <= 0.0 or rate_val > 1.0:
        raise ValueError("timeout_rate must be > 0.0 and <= 1.0.")
    merged["timeout_rate"] = round(rate_val, 4)

    return merged


def _resolve_corr_id(correlation_id: str | None = None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def _safe_redis_get_int(redis_client: Any, key: str) -> int:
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


def _acquire_group_window(
    redis_client: Any,
    *,
    tenant_scope: str,
    alert_type: str,
    provider: str,
    operation: str,
    cooldown_seconds: int,
) -> dict[str, Any]:
    """
    Track repeated failures in Redis (and in-memory fallback) to prevent alert storms.
    Returns ``(suppressed, grouped_count, group_key)``.
    """
    group_key = f"{alert_type}:{provider}:{operation}"[:96]
    scoped_id = f"{tenant_scope}:{group_key}"
    cooldown_key = f"alerts:integration:cooldown:{scoped_id}"
    count_key = f"alerts:integration:group_count:{scoped_id}"

    # Check in-memory cooldown first or when Redis is absent/degraded
    now_mono = time.monotonic()
    with _lock:
        entry = _in_memory_cooldowns.get(scoped_id)
        if cooldown_seconds > 0 and entry is not None and entry["expires_at"] > now_mono:
            entry["count"] += 1
            mem_suppressed = True
            mem_count = entry["count"]
        else:
            _in_memory_cooldowns[scoped_id] = {
                "expires_at": now_mono + max(0, cooldown_seconds),
                "count": 1,
            }
            mem_suppressed = False
            mem_count = 1

    redis_suppressed = mem_suppressed
    grouped_count = mem_count
    if redis_client is not None:
        try:
            existing_cooldown = redis_client.get(cooldown_key)
            grouped_count = int(redis_client.incr(count_key) or mem_count)
            if cooldown_seconds > 0:
                if existing_cooldown:
                    redis_suppressed = True
                else:
                    redis_suppressed = False
                    if hasattr(redis_client, "setex"):
                        redis_client.setex(cooldown_key, cooldown_seconds, "1")
                    else:
                        redis_client.set(cooldown_key, "1", ex=cooldown_seconds)
                    if hasattr(redis_client, "expire"):
                        redis_client.expire(count_key, max(cooldown_seconds * 2, 60))
        except Exception:
            pass

    return {
        "group_key": group_key,
        "suppressed": bool(redis_suppressed or mem_suppressed) if cooldown_seconds > 0 else False,
        "grouped_count": max(1, grouped_count),
    }


def _route_alert_to_operations(
    *,
    db: Any,
    redis_client: Any,
    alert_payload: dict[str, Any],
    suppressed: bool,
    operator_id: str,
    notify_callback: Callable[[dict[str, Any]], Any] | None,
) -> dict[str, Any]:
    """Route non-secret alert payload through existing FieldOps notification & monitoring paths."""
    routed_channels: list[str] = []
    tenant_id = alert_payload.get("tenant_id")
    group_key = alert_payload["group_key"]
    grouped_count = int(alert_payload.get("grouped_count", 1))
    safe_reason = alert_payload["reason"]
    provider = alert_payload["provider"]
    operation = alert_payload["operation"]
    alert_type = alert_payload["alert_type"]
    severity = alert_payload["severity"]
    corr_id = alert_payload["correlation_id"]
    entity_id = alert_payload.get("entity_id")

    # 1. PostgreSQL durable InAppNotification + AuditEvent (when db & tenant_id are provided)
    if db is not None and tenant_id:
        try:
            bind = db.get_bind() if hasattr(db, "get_bind") else None
            inspector = sa_inspect(bind) if bind is not None else None
            has_notifs = bool(inspector.has_table("notifications")) if inspector is not None else False
            has_audits = bool(inspector.has_table("audit_events")) if inspector is not None else False

            if has_notifs:
                from ..models import InAppNotification

                existing = (
                    db.query(InAppNotification)
                    .filter(
                        InAppNotification.tenant_id == str(tenant_id),
                        InAppNotification.recipient_role == "admin",
                        InAppNotification.recipient_id == operator_id,
                        InAppNotification.group_key == group_key,
                    )
                    .first()
                )
                if existing is not None:
                    meta = dict(existing.notification_metadata or {})
                    meta.update(
                        {
                            "provider": provider,
                            "operation": operation,
                            "alert_type": alert_type,
                            "severity": severity,
                            "grouped_count": grouped_count,
                            "last_correlation_id": corr_id,
                        }
                    )
                    existing.notification_metadata = meta
                    existing.body = f"[{severity}] {provider}.{operation} triggered {alert_type} (occurrences={grouped_count}): {safe_reason}"[:500]
                    routed_channels.append("in_app_grouped")
                elif not suppressed:
                    notif = InAppNotification(
                        id=str(uuid.uuid4()),
                        tenant_id=str(tenant_id),
                        recipient_id=operator_id,
                        recipient_role="admin",
                        job_id=str(entity_id)[:36] if entity_id is not None else None,
                        type="integration_alert",
                        title=f"Integration Alert: {provider}.{operation} ({alert_type})"[:200],
                        body=f"[{severity}] {provider}.{operation} triggered {alert_type}: {safe_reason}"[:500],
                        status="UNREAD",
                        priority="HIGH" if severity == "CRITICAL" else "NORMAL",
                        action_url="/admin/metrics/integrations",
                        action_type="VIEW_INTEGRATION_ALERTS",
                        group_key=group_key,
                        notification_metadata={
                            "provider": provider,
                            "operation": operation,
                            "alert_type": alert_type,
                            "severity": severity,
                            "grouped_count": grouped_count,
                            "correlation_id": corr_id,
                        },
                    )
                    db.add(notif)
                    routed_channels.append("in_app")

            if has_audits and not suppressed:
                from ..models import AuditEvent

                db.add(
                    AuditEvent(
                        tech_id="system",
                        tenant_id=str(tenant_id),
                        event_type="INTEGRATION_FAILURE_ALERT",
                        old_status=None,
                        new_status=severity,
                        reason=safe_reason[:500],
                        job_id=str(entity_id)[:36] if entity_id is not None else None,
                        actor_id="system",
                        details={
                            "provider": provider,
                            "operation": operation,
                            "alert_type": alert_type,
                            "severity": severity,
                            "grouped_count": grouped_count,
                            "group_key": group_key,
                        },
                        timestamp=datetime.now(timezone.utc),
                        correlation_id=corr_id[:36],
                    )
                )
                routed_channels.append("audit_log")

            if routed_channels:
                db.commit()
        except Exception as db_exc:
            try:
                db.rollback()
            except Exception:
                pass
            logger.warning(
                "Integration alert DB persistence skipped cleanly: %s",
                type(db_exc).__name__,
                extra={
                    "provider": provider,
                    "operation": operation,
                    "alert_type": alert_type,
                    "tenant_id": tenant_id,
                    "correlation_id": corr_id,
                },
            )

    # 2. Redis operational Pub/Sub channel (when dispatched, not suppressed)
    if not suppressed and redis_client is not None and hasattr(redis_client, "publish"):
        try:
            redis_client.publish(
                "dispatch_events",
                json.dumps(
                    {
                        "event": "integration.alert",
                        "tenant_id": tenant_id,
                        "provider": provider,
                        "operation": operation,
                        "alert_type": alert_type,
                        "severity": severity,
                        "grouped_count": grouped_count,
                        "correlation_id": corr_id,
                    }
                ),
            )
            routed_channels.append("redis_pubsub")
        except Exception:
            pass

    # 3. MetricsCollector alert tracking & metrics counters
    if not suppressed:
        try:
            from ..runtime.metrics import runtime_metrics_collector

            runtime_metrics_collector.record_integration_alert(
                provider=provider,
                operation=operation,
                alert_type=alert_type,
                severity=severity,
                grouped_count=grouped_count,
                tenant_id=tenant_id,
                correlation_id=corr_id,
            )
            routed_channels.append("metrics_collector")
        except Exception:
            pass

    # 4. Optional operator notification callback (when not suppressed)
    if not suppressed and notify_callback is not None:
        notify_callback(dict(alert_payload))
        routed_channels.append("operator_callback")

    return {"routed_channels": routed_channels}


def trigger_integration_failure_alert(
    *,
    alert_type: str,
    provider: str,
    operation: str = "default",
    reason: str | None = None,
    severity: str | None = None,
    observed_value: int | float | None = None,
    threshold_value: int | float | None = None,
    cooldown_seconds: int = DEFAULT_ALERT_THRESHOLDS["cooldown_seconds"],
    db: Any = None,
    redis_client: Any = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    operator_id: str = "ops-admin",
    notify_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """
    Emit a grouped, redacted operational alert for an integration failure condition.
    Repeated triggers within ``cooldown_seconds`` are grouped instead of causing alert storms.
    """
    norm_type = normalize_alert_type(alert_type)
    safe_prov = normalize_metric_provider(provider)
    safe_op = normalize_metric_operation(operation)
    resolved_corr = _resolve_corr_id(correlation_id)
    resolved_sev = (
        str(severity).strip().upper()
        if severity and str(severity).strip().upper() in {"WARNING", "CRITICAL"}
        else _ALERT_SEVERITY_BY_TYPE[norm_type]
    )
    cooldown = validate_alert_thresholds({"cooldown_seconds": cooldown_seconds})["cooldown_seconds"]
    tenant_scope = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else "global"
    safe_reason = sanitize_integration_error(
        reason or f"{safe_prov}.{safe_op} triggered {norm_type}",
        fallback=f"{norm_type} threshold crossed",
    )

    window = _acquire_group_window(
        redis_client,
        tenant_scope=tenant_scope,
        alert_type=norm_type,
        provider=safe_prov,
        operation=safe_op,
        cooldown_seconds=cooldown,
    )
    suppressed = window["suppressed"]
    grouped_count = window["grouped_count"]
    group_key = window["group_key"]

    if redis_client is not None:
        try:
            counter_name = "suppressed" if suppressed else "dispatched"
            redis_client.incr(f"metrics:integration_alerts_{counter_name}_total")
            redis_client.incr(f"metrics:integration_alerts_{counter_name}:{norm_type}")
        except Exception:
            pass

    alert_payload = {
        "alert_id": str(uuid.uuid4()),
        "alert_type": norm_type,
        "severity": resolved_sev,
        "provider": safe_prov,
        "operation": safe_op,
        "group_key": group_key,
        "grouped_count": grouped_count,
        "grouped": grouped_count > 1,
        "dispatched": not suppressed,
        "suppressed": suppressed,
        "observed_value": observed_value,
        "threshold_value": threshold_value,
        "reason": safe_reason,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "triggered_at": datetime.now(timezone.utc).isoformat(),
    }

    if suppressed:
        logger.info(
            "Grouped repeated integration failure alert (storm suppressed): type=%s provider=%s operation=%s count=%s",
            norm_type,
            safe_prov,
            safe_op,
            grouped_count,
            extra={
                "alert_type": norm_type,
                "provider": safe_prov,
                "operation": safe_op,
                "grouped_count": grouped_count,
                "suppressed": True,
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": resolved_corr,
            },
        )
    else:
        logger.warning(
            "Integration failure alert triggered: type=%s provider=%s operation=%s severity=%s",
            norm_type,
            safe_prov,
            safe_op,
            resolved_sev,
            extra={
                "alert_type": norm_type,
                "provider": safe_prov,
                "operation": safe_op,
                "severity": resolved_sev,
                "grouped_count": grouped_count,
                "suppressed": False,
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": resolved_corr,
            },
        )

    routing = _route_alert_to_operations(
        db=db,
        redis_client=redis_client,
        alert_payload=alert_payload,
        suppressed=suppressed,
        operator_id=operator_id,
        notify_callback=notify_callback,
    )
    alert_payload["routed_channels"] = routing["routed_channels"]
    return alert_payload


def evaluate_integration_alert_thresholds(
    *,
    redis_client: Any = None,
    db: Any = None,
    provider: str | None = None,
    operation: str | None = None,
    thresholds: Mapping[str, Any] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    operator_id: str = "ops-admin",
    notify_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """
    Evaluate integration metrics, timeout rates, quota pressure, and retry exhaustions
    against actionable thresholds and emit grouped operational alerts when crossed.
    """
    resolved_corr = _resolve_corr_id(correlation_id)
    cfg = validate_alert_thresholds(thresholds)
    metrics_report = get_integration_metrics_report(
        redis_client,
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=resolved_corr,
    )
    triggered: list[dict[str, Any]] = []

    for dim_entry in (metrics_report.get("dimensions") or {}).values():
        prov = dim_entry["provider"]
        op = dim_entry["operation"]
        calls = int(dim_entry.get("calls", 0))
        failures = int(dim_entry.get("failure", 0))
        timeouts = int(dim_entry.get("timeout", 0))
        timeout_rate = (timeouts / calls) if calls > 0 else 0.0

        # 1. Provider failure / elevated timeout rate threshold
        failure_breach = failures >= cfg["provider_failure_count"] or timeouts >= cfg["timeout_count"]
        rate_breach = calls >= cfg["min_calls_for_rate"] and timeout_rate >= cfg["timeout_rate"]
        if failure_breach or rate_breach:
            reason = (
                f"timeout_rate={timeout_rate:.2f} over {calls} calls"
                if rate_breach
                else f"failures={failures}, timeouts={timeouts}"
            )
            triggered.append(
                trigger_integration_failure_alert(
                    alert_type="provider_failure",
                    provider=prov,
                    operation=op,
                    reason=reason,
                    observed_value=round(timeout_rate, 4) if rate_breach else max(failures, timeouts),
                    threshold_value=cfg["timeout_rate"] if rate_breach else cfg["provider_failure_count"],
                    cooldown_seconds=cfg["cooldown_seconds"],
                    db=db,
                    redis_client=redis_client,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                    operator_id=operator_id,
                    notify_callback=notify_callback,
                )
            )

    # 2. Quota pressure threshold check (Google Maps + rate limit counter)
    if provider is None or normalize_metric_provider(provider) == "google_maps":
        pressure_active = _safe_redis_get_int(redis_client, "metrics:maps_quota_pressure_active") == 1
        rl_failures = _safe_redis_get_int(redis_client, "metrics:maps_api_rate_limit_failures")
        if pressure_active or rl_failures >= cfg["quota_pressure_failures"]:
            triggered.append(
                trigger_integration_failure_alert(
                    alert_type="quota_pressure",
                    provider="google_maps",
                    operation=operation or "distance_matrix",
                    reason=f"Sustained Maps quota/rate-limit pressure (failures={rl_failures})",
                    observed_value=rl_failures,
                    threshold_value=cfg["quota_pressure_failures"],
                    cooldown_seconds=cfg["cooldown_seconds"],
                    db=db,
                    redis_client=redis_client,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    correlation_id=resolved_corr,
                    operator_id=operator_id,
                    notify_callback=notify_callback,
                )
            )

    # 3. Retry exhaustion threshold check
    if redis_client is not None:
        term_total = _safe_redis_get_int(redis_client, "metrics:integration_retry_terminal_total")
        if term_total == 0:
            # Aggregate per-class terminal failure counters if top-level absent
            target_classes = (
                [normalize_metric_provider(provider)]
                if provider is not None
                else ["sms", "email", "push", "maps"]
            )
            for cls_name in target_classes:
                cls_term = _safe_redis_get_int(redis_client, f"metrics:integration_retry_terminal_total:{cls_name}")
                if cls_term >= cfg["retry_exhaustion_count"]:
                    triggered.append(
                        trigger_integration_failure_alert(
                            alert_type="retry_exhaustion",
                            provider=cls_name,
                            operation=operation or "default",
                            reason=f"Retry exhaustion reached ({cls_term} terminal failure(s))",
                            observed_value=cls_term,
                            threshold_value=cfg["retry_exhaustion_count"],
                            cooldown_seconds=cfg["cooldown_seconds"],
                            db=db,
                            redis_client=redis_client,
                            tenant_id=tenant_id,
                            entity_id=entity_id,
                            correlation_id=resolved_corr,
                            operator_id=operator_id,
                            notify_callback=notify_callback,
                        )
                    )

    return {
        **get_integration_failure_alerts_status(),
        "thresholds": cfg,
        "alerts_evaluated": len(triggered),
        "alerts_dispatched": sum(1 for a in triggered if a["dispatched"]),
        "alerts_suppressed": sum(1 for a in triggered if a["suppressed"]),
        "alerts": triggered,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
    }


def get_integration_failure_alerts_status() -> dict[str, Any]:
    """Return canonical status contract for Add integration failure alerts."""
    return {
        "status": DEFAULT_INTEGRATION_FAILURE_ALERTS_CONFIG["status"],
        "alert_types": list(INTEGRATION_ALERT_TYPES),
    }


def get_integration_failure_alerts_config(
    *,
    thresholds: Mapping[str, Any] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return actionable threshold & alert routing configuration."""
    resolved_corr = _resolve_corr_id(correlation_id)
    validated = validate_alert_thresholds(thresholds)
    return {
        "status": "ENABLED",
        "alert_types": list(INTEGRATION_ALERT_TYPES),
        "thresholds": validated,
        "alert_storm_grouping_enabled": True,
        "operational_channels": ["in_app_notification", "audit_event", "redis_pubsub", "metrics_collector"],
        "secrets_and_pii_excluded": True,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_integration_failure_alerts_status(),
    }


def add_integration_failure_alerts(
    *,
    redis_client: Any = None,
    db: Any = None,
    provider: str | None = None,
    operation: str | None = None,
    thresholds: Mapping[str, Any] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add integration failure alerts.
    Expected Output (JSON):
    {
        "status": "ENABLED",
        "alert_types": ["provider_failure", "quota_pressure", "retry_exhaustion"]
    }
    """
    if (
        not run_checks
        and redis_client is None
        and db is None
        and provider is None
        and operation is None
        and thresholds is None
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return get_integration_failure_alerts_status()

    eval_report = evaluate_integration_alert_thresholds(
        redis_client=redis_client,
        db=db,
        provider=provider,
        operation=operation,
        thresholds=thresholds,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        **eval_report,
        "config": get_integration_failure_alerts_config(
            thresholds=thresholds,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=eval_report["correlation_id"],
        ),
    }


AddIntegrationFailureAlerts = add_integration_failure_alerts
Add_integration_failure_alerts = add_integration_failure_alerts
