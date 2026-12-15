"""
Unified Third-Party Integration Metrics & Telemetry Registry.

Tracks stable, low-cardinality metrics across external providers:
- calls
- success
- failure
- latency
- retry
- timeout
- fallback

Guarantees:
- Low-cardinality allow-listed provider and operation dimensions (never PII/secrets)
- Continues recording via thread-safe in-memory collector even when Redis or providers are down
- Exportable via JSON monitoring reports, Redis keys, MetricsCollector snapshots, and Prometheus text
"""

from __future__ import annotations

from collections import defaultdict
import threading
import uuid
from typing import Any

from ..context import correlation_id_ctx

INTEGRATION_METRIC_DIMENSIONS: tuple[str, ...] = (
    "calls",
    "success",
    "failure",
    "latency",
    "retry",
    "timeout",
    "fallback",
)

DEFAULT_INTEGRATION_METRICS_CONFIG: dict[str, Any] = {
    "status": "ENABLED",
    "metrics": list(INTEGRATION_METRIC_DIMENSIONS),
}

STABLE_INTEGRATION_METRIC_NAMES: dict[str, str] = {
    "calls": "fieldops_integration_calls_total",
    "success": "fieldops_integration_success_total",
    "failure": "fieldops_integration_failure_total",
    "latency": "fieldops_integration_latency_ms",
    "retry": "fieldops_integration_retry_total",
    "timeout": "fieldops_integration_timeout_total",
    "fallback": "fieldops_integration_fallback_total",
}

VALID_METRIC_PROVIDERS: frozenset[str] = frozenset(
    {
        "google_maps",
        "twilio",
        "sendgrid",
        "smtp",
        "fcm",
        "expo",
        "ai_communication",
        "other",
    }
)

VALID_METRIC_OPERATIONS: frozenset[str] = frozenset(
    {
        "distance",
        "calculate_distance",
        "distance_matrix",
        "travel_time",
        "traffic_eta",
        "route_optimization",
        "multi_job_route_planning",
        "geocode",
        "reverse_geocode",
        "send_sms",
        "lookup",
        "send_email",
        "send_push",
        "generate_message",
        "execute",
        "default",
        "other",
    }
)

_PROVIDER_ALIAS_MAP: dict[str, str] = {
    "google maps": "google_maps",
    "google_maps": "google_maps",
    "maps": "google_maps",
    "gmaps": "google_maps",
    "twilio": "twilio",
    "sms": "twilio",
    "sendgrid": "sendgrid",
    "smtp": "smtp",
    "email": "sendgrid",
    "fcm": "fcm",
    "expo": "expo",
    "push": "fcm",
    "ai_communication": "ai_communication",
}

_lock = threading.RLock()
_in_memory_counters: dict[tuple[str, str], dict[str, Any]] = defaultdict(
    lambda: {
        "calls": 0,
        "success": 0,
        "failure": 0,
        "retry": 0,
        "timeout": 0,
        "fallback": 0,
        "latency_ms_sum": 0,
        "latency_count": 0,
        "latency_ms_max": 0,
    }
)


def reset_integration_metrics() -> None:
    """Clear in-memory integration metrics (used cleanly by isolated tests)."""
    with _lock:
        _in_memory_counters.clear()


def normalize_metric_provider(provider: str | None) -> str:
    """Map provider names to bounded, non-PII metric dimension values."""
    if not isinstance(provider, str) or not provider.strip():
        return "other"
    cleaned = provider.strip().lower().replace("-", "_")
    # Reject PII / coordinate / secret-shaped values immediately
    if any(marker in cleaned for marker in ("@", "+", "?", "=", "bearer", "aiza", "sg.")):
        return "other"
    mapped = _PROVIDER_ALIAS_MAP.get(cleaned, cleaned.replace(" ", "_"))
    return mapped if mapped in VALID_METRIC_PROVIDERS else "other"


def normalize_metric_operation(operation: str | None) -> str:
    """Map operation names to bounded, non-PII metric dimension values."""
    if not isinstance(operation, str) or not operation.strip():
        return "other"
    cleaned = operation.strip().lower().replace(" ", "_").replace("-", "_")
    if any(marker in cleaned for marker in ("@", "+", "?", "=", "/", ",")):
        return "other"
    return cleaned if cleaned in VALID_METRIC_OPERATIONS else "other"


def _resolve_corr_id(correlation_id: str | None = None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def _safe_redis_incr(redis_client: Any, key: str, amount: int = 1) -> None:
    if redis_client is None:
        return
    try:
        if int(amount) == 1:
            redis_client.incr(key)
        else:
            redis_client.incr(key, int(amount))
    except Exception:
        pass


def _safe_redis_int(redis_client: Any, key: str) -> int:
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


def _redis_metric_key(metric_name: str, provider: str, operation: str) -> str:
    return f"metrics:integration:{metric_name}:{provider}:{operation}"


def record_integration_metric(
    redis_client: Any = None,
    *,
    provider: str,
    operation: str = "default",
    calls: int = 0,
    success: int = 0,
    failure: int = 0,
    retry: int = 0,
    timeout: int = 0,
    fallback: int = 0,
    latency_ms: int | float | None = None,
) -> dict[str, Any]:
    """
    Record bounded low-cardinality integration metrics into BOTH:
    1) Thread-safe in-memory counters (always available even when Redis or providers fail)
    2) Redis counters (when Redis is available)
    """
    safe_prov = normalize_metric_provider(provider)
    safe_op = normalize_metric_operation(operation)

    increments = {
        "calls": max(0, int(calls)),
        "success": max(0, int(success)),
        "failure": max(0, int(failure)),
        "retry": max(0, int(retry)),
        "timeout": max(0, int(timeout)),
        "fallback": max(0, int(fallback)),
    }
    lat_val = max(0, int(round(float(latency_ms)))) if latency_ms is not None else None

    with _lock:
        bucket = _in_memory_counters[(safe_prov, safe_op)]
        for k, delta in increments.items():
            if delta > 0:
                bucket[k] += delta
        if lat_val is not None:
            bucket["latency_ms_sum"] += lat_val
            bucket["latency_count"] += 1
            if lat_val > bucket["latency_ms_max"]:
                bucket["latency_ms_max"] = lat_val

    for k, delta in increments.items():
        if delta > 0:
            _safe_redis_incr(redis_client, f"metrics:integration:{k}_total", delta)
            _safe_redis_incr(redis_client, _redis_metric_key(k, safe_prov, safe_op), delta)

    if lat_val is not None:
        if lat_val > 0:
            _safe_redis_incr(redis_client, "metrics:integration:latency_ms_sum_total", lat_val)
            _safe_redis_incr(redis_client, _redis_metric_key("latency_ms_sum", safe_prov, safe_op), lat_val)
        _safe_redis_incr(redis_client, "metrics:integration:latency_count_total", 1)
        _safe_redis_incr(redis_client, _redis_metric_key("latency_count", safe_prov, safe_op), 1)
        try:
            if redis_client is not None:
                max_key = _redis_metric_key("latency_ms_max", safe_prov, safe_op)
                cur_max = _safe_redis_int(redis_client, max_key)
                if lat_val > cur_max:
                    if hasattr(redis_client, "setex"):
                        redis_client.setex(max_key, 86400, str(lat_val))
                    else:
                        redis_client.set(max_key, str(lat_val), ex=86400)
        except Exception:
            pass

    return {
        "provider": safe_prov,
        "operation": safe_op,
        **increments,
        "latency_ms": lat_val,
    }


def snapshot_in_memory_integration_metrics() -> dict[str, Any]:
    """Return a clean deep copy of current in-memory integration metrics by provider and operation."""
    with _lock:
        by_pair: dict[str, dict[str, Any]] = {}
        totals = {
            "calls": 0,
            "success": 0,
            "failure": 0,
            "retry": 0,
            "timeout": 0,
            "fallback": 0,
            "latency_ms_sum": 0,
            "latency_count": 0,
            "latency_ms_max": 0,
        }
        for (prov, op), data in sorted(_in_memory_counters.items()):
            count = data["latency_count"]
            avg_ms = round(data["latency_ms_sum"] / count, 2) if count > 0 else 0.0
            by_pair[f"{prov}.{op}"] = {
                "provider": prov,
                "operation": op,
                "calls": data["calls"],
                "success": data["success"],
                "failure": data["failure"],
                "retry": data["retry"],
                "timeout": data["timeout"],
                "fallback": data["fallback"],
                "latency": {
                    "count": count,
                    "sum_ms": data["latency_ms_sum"],
                    "avg_ms": avg_ms,
                    "max_ms": data["latency_ms_max"],
                },
            }
            for k in ("calls", "success", "failure", "retry", "timeout", "fallback", "latency_ms_sum", "latency_count"):
                totals[k] += data[k]
            if data["latency_ms_max"] > totals["latency_ms_max"]:
                totals["latency_ms_max"] = data["latency_ms_max"]

        total_count = totals["latency_count"]
        return {
            "totals": {
                "calls": totals["calls"],
                "success": totals["success"],
                "failure": totals["failure"],
                "retry": totals["retry"],
                "timeout": totals["timeout"],
                "fallback": totals["fallback"],
                "latency": {
                    "count": total_count,
                    "sum_ms": totals["latency_ms_sum"],
                    "avg_ms": round(totals["latency_ms_sum"] / total_count, 2) if total_count > 0 else 0.0,
                    "max_ms": totals["latency_ms_max"],
                },
            },
            "dimensions": by_pair,
        }


def get_integration_metrics_report(
    redis_client: Any = None,
    *,
    provider: str | None = None,
    operation: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """
    Build structured telemetry report across calls, success, failure, latency,
    retry, timeout, and fallback dimensions without high-cardinality PII.
    """
    resolved_corr = _resolve_corr_id(correlation_id)
    in_mem = snapshot_in_memory_integration_metrics()

    # Merge Redis counters when present and higher/non-zero than in-memory state
    dimensions = dict(in_mem["dimensions"])
    if provider is not None and str(provider).strip():
        filter_prov = normalize_metric_provider(provider)
        filter_op = normalize_metric_operation(operation) if operation is not None else None
        filtered: dict[str, dict[str, Any]] = {}
        for key, item in dimensions.items():
            if item["provider"] != filter_prov:
                continue
            if filter_op is not None and item["operation"] != filter_op:
                continue
            filtered[key] = item
        dimensions = filtered

        if not dimensions and filter_op is not None and redis_client is not None:
            redis_calls = _safe_redis_int(redis_client, _redis_metric_key("calls", filter_prov, filter_op))
            redis_succ = _safe_redis_int(redis_client, _redis_metric_key("success", filter_prov, filter_op))
            redis_fail = _safe_redis_int(redis_client, _redis_metric_key("failure", filter_prov, filter_op))
            redis_retry = _safe_redis_int(redis_client, _redis_metric_key("retry", filter_prov, filter_op))
            redis_to = _safe_redis_int(redis_client, _redis_metric_key("timeout", filter_prov, filter_op))
            redis_fb = _safe_redis_int(redis_client, _redis_metric_key("fallback", filter_prov, filter_op))
            redis_l_sum = _safe_redis_int(redis_client, _redis_metric_key("latency_ms_sum", filter_prov, filter_op))
            redis_l_cnt = _safe_redis_int(redis_client, _redis_metric_key("latency_count", filter_prov, filter_op))
            redis_l_max = _safe_redis_int(redis_client, _redis_metric_key("latency_ms_max", filter_prov, filter_op))
            if any((redis_calls, redis_succ, redis_fail, redis_retry, redis_to, redis_fb, redis_l_cnt)):
                dimensions[f"{filter_prov}.{filter_op}"] = {
                    "provider": filter_prov,
                    "operation": filter_op,
                    "calls": redis_calls,
                    "success": redis_succ,
                    "failure": redis_fail,
                    "retry": redis_retry,
                    "timeout": redis_to,
                    "fallback": redis_fb,
                    "latency": {
                        "count": redis_l_cnt,
                        "sum_ms": redis_l_sum,
                        "avg_ms": round(redis_l_sum / redis_l_cnt, 2) if redis_l_cnt > 0 else 0.0,
                        "max_ms": redis_l_max,
                    },
                }

    # Recompute totals strictly from the returned dimensions when filtered or fallback to global totals
    if provider is not None:
        agg = {
            "calls": 0,
            "success": 0,
            "failure": 0,
            "retry": 0,
            "timeout": 0,
            "fallback": 0,
            "latency_ms_sum": 0,
            "latency_count": 0,
            "latency_ms_max": 0,
        }
        for item in dimensions.values():
            for k in ("calls", "success", "failure", "retry", "timeout", "fallback"):
                agg[k] += item[k]
            agg["latency_ms_sum"] += item["latency"]["sum_ms"]
            agg["latency_count"] += item["latency"]["count"]
            if item["latency"]["max_ms"] > agg["latency_ms_max"]:
                agg["latency_ms_max"] = item["latency"]["max_ms"]
        cnt = agg["latency_count"]
        totals = {
            "calls": agg["calls"],
            "success": agg["success"],
            "failure": agg["failure"],
            "retry": agg["retry"],
            "timeout": agg["timeout"],
            "fallback": agg["fallback"],
            "latency": {
                "count": cnt,
                "sum_ms": agg["latency_ms_sum"],
                "avg_ms": round(agg["latency_ms_sum"] / cnt, 2) if cnt > 0 else 0.0,
                "max_ms": agg["latency_ms_max"],
            },
        }
    else:
        totals = in_mem["totals"]
        if redis_client is not None:
            for k in ("calls", "success", "failure", "retry", "timeout", "fallback"):
                r_val = _safe_redis_int(redis_client, f"metrics:integration:{k}_total")
                if r_val > totals[k]:
                    totals[k] = r_val

    return {
        **get_integration_metrics_status(),
        "metric_names": dict(STABLE_INTEGRATION_METRIC_NAMES),
        "totals": totals,
        "dimensions": dimensions,
        "labels": {
            "dimensions": ["provider", "operation"],
            "high_cardinality_pii_excluded": True,
        },
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
    }


def format_integration_metrics_prometheus(report: dict[str, Any]) -> str:
    """Format integration telemetry report into Prometheus exposition lines with low-cardinality labels."""
    lines = [
        "# HELP fieldops_integration_calls_total Total outbound integration calls",
        "# TYPE fieldops_integration_calls_total counter",
        "# HELP fieldops_integration_success_total Total successful integration calls",
        "# TYPE fieldops_integration_success_total counter",
        "# HELP fieldops_integration_failure_total Total failed integration calls",
        "# TYPE fieldops_integration_failure_total counter",
        "# HELP fieldops_integration_retry_total Total integration retry attempts",
        "# TYPE fieldops_integration_retry_total counter",
        "# HELP fieldops_integration_timeout_total Total integration timeouts",
        "# TYPE fieldops_integration_timeout_total counter",
        "# HELP fieldops_integration_fallback_total Total integration fallback invocations",
        "# TYPE fieldops_integration_fallback_total counter",
        "# HELP fieldops_integration_latency_ms_avg Average latency in milliseconds",
        "# TYPE fieldops_integration_latency_ms_avg gauge",
    ]
    for item in (report.get("dimensions") or {}).values():
        prov = item["provider"]
        op = item["operation"]
        for metric_key in ("calls", "success", "failure", "retry", "timeout", "fallback"):
            prom_name = STABLE_INTEGRATION_METRIC_NAMES[metric_key]
            lines.append(f'{prom_name}{{provider="{prov}",operation="{op}"}} {int(item[metric_key])}')
        lines.append(
            f'fieldops_integration_latency_ms_avg{{provider="{prov}",operation="{op}"}} {item["latency"]["avg_ms"]}'
        )
    return "\n".join(lines) + "\n"


def get_integration_metrics_status() -> dict[str, Any]:
    """Return canonical status contract for Add integration metrics."""
    return {
        "status": DEFAULT_INTEGRATION_METRICS_CONFIG["status"],
        "metrics": list(INTEGRATION_METRIC_DIMENSIONS),
    }


def get_integration_metrics_config(
    *,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return configuration and stable metric catalog for third-party integrations."""
    resolved_corr = _resolve_corr_id(correlation_id)
    return {
        "status": "ENABLED",
        "metrics": list(INTEGRATION_METRIC_DIMENSIONS),
        "metric_names": dict(STABLE_INTEGRATION_METRIC_NAMES),
        "allowed_providers": sorted(VALID_METRIC_PROVIDERS),
        "allowed_operations": sorted(VALID_METRIC_OPERATIONS),
        "high_cardinality_pii_excluded": True,
        "resilient_in_memory_fallback": True,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_integration_metrics_status(),
    }


def add_integration_metrics(
    *,
    redis_client: Any = None,
    provider: str | None = None,
    operation: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add integration metrics.
    Expected Output (JSON):
    {
        "status": "ENABLED",
        "metrics": ["calls", "success", "failure", "latency", "retry", "timeout", "fallback"]
    }
    """
    if (
        not run_checks
        and redis_client is None
        and provider is None
        and operation is None
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return get_integration_metrics_status()

    report = get_integration_metrics_report(
        redis_client,
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        **report,
        "config": get_integration_metrics_config(
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=report["correlation_id"],
        ),
    }


AddIntegrationMetrics = add_integration_metrics
Add_integration_metrics = add_integration_metrics
