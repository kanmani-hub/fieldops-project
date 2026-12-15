"""
Unified Third-Party Provider Health & Readiness Checks.

Exposes non-destructive health and readiness signals for:
- FCM / Expo Push ("fcm")
- Twilio SMS ("twilio")
- SendGrid Email ("sendgrid")
- Google Maps ("google_maps")

Guarantees:
- Distinguishes configuration readiness from live provider availability
- Never performs unsafe or billable live operations by default
- Tracks degraded and open-circuit states via Redis and runtime metrics
- Scrubs secrets, raw credentials, tokens, and PII from all responses and logs
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import logging
import os
import re
import uuid
from typing import Any

from ..context import correlation_id_ctx
from .integration_errors import sanitize_integration_error

logger = logging.getLogger("fieldops")

PROVIDER_HEALTH_STATES: tuple[str, ...] = ("READY", "DEGRADED", "UNAVAILABLE")
PROVIDER_HEALTH_STATE_CODES: dict[str, int] = {
    "UNAVAILABLE": 0,
    "DEGRADED": 1,
    "READY": 2,
}
SUPPORTED_HEALTH_PROVIDERS: tuple[str, ...] = ("fcm", "twilio", "sendgrid", "google_maps")
DEFAULT_PROVIDER_HEALTH_CONFIG: dict[str, Any] = {
    "status": "ENABLED",
    "health_states": list(PROVIDER_HEALTH_STATES),
}

DEFAULT_TIMEOUT_DEGRADED_THRESHOLD = 3
DEFAULT_TERMINAL_DEGRADED_THRESHOLD = 3

_PROVIDER_ALIASES: dict[str, str] = {
    "fcm": "fcm",
    "push": "fcm",
    "expo": "fcm",
    "firebase": "fcm",
    "twilio": "twilio",
    "sms": "twilio",
    "twilio_sms": "twilio",
    "sendgrid": "sendgrid",
    "email": "sendgrid",
    "google_maps": "google_maps",
    "google-maps": "google_maps",
    "maps": "google_maps",
    "gmaps": "google_maps",
}

_PROVIDER_CHANNELS: dict[str, str] = {
    "fcm": "push",
    "twilio": "sms",
    "sendgrid": "email",
    "google_maps": "maps",
}

_PROVIDER_RETRY_CLASSES: dict[str, str] = {
    "fcm": "push",
    "twilio": "sms",
    "sendgrid": "email",
    "google_maps": "maps",
}

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "auth_token",
        "private_key",
        "secret",
        "password",
        "client_secret",
        "service_account_json",
        "expo_access_token",
        "access_token",
        "token",
        "account_sid",
        "from_email",
        "from_number",
    }
)


def normalize_health_provider(provider: str) -> str:
    """Validate and normalize provider identifier to one of the supported providers."""
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a non-empty string.")
    cleaned = re.sub(r"[\s]+", "_", provider.strip().lower())
    normalized = _PROVIDER_ALIASES.get(cleaned)
    if normalized is None:
        raise ValueError(
            f"Unsupported provider '{provider}'. Supported providers: {list(SUPPORTED_HEALTH_PROVIDERS)}"
        )
    return normalized


def _resolve_correlation_id(correlation_id: str | None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def _read_redis_str(redis_client: Any, key: str) -> str | None:
    if redis_client is None:
        return None
    try:
        raw = redis_client.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return str(raw).strip()
    except Exception:
        return None


def _read_redis_int(redis_client: Any, key: str) -> int:
    val = _read_redis_str(redis_client, key)
    if not val:
        return 0
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return 0


def _sanitize_health_payload(value: Any) -> Any:
    """Recursively ensure no credential keys or raw secrets appear in health responses."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).strip().lower()
            if key_lower in _SENSITIVE_KEY_NAMES:
                continue
            sanitized[k] = _sanitize_health_payload(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_health_payload(item) for item in value]
    if isinstance(value, str):
        return sanitize_integration_error(value, fallback="")
    return value


def _env_bool(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = str(env.get(key, "") or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _evaluate_provider_config(
    provider: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run existing non-destructive configuration checks without sending live requests."""
    source = os.environ if env is None else env

    if provider == "fcm":
        from .fcm import validate_firebase_credentials

        res = validate_firebase_credentials(env=source)
        cred_valid = bool(res.get("credentials_valid"))
        cred_configured = bool(res.get("credentials_configured"))
        val_err = res.get("validation_error")
        if cred_valid:
            readiness = "CONFIGURED"
        elif val_err or cred_configured:
            readiness = "MISCONFIGURED"
        else:
            readiness = "UNCONFIGURED"
        return {
            "config_ready": cred_valid,
            "config_readiness": readiness,
            "simulation_mode": False,
            "credential_source": str(res.get("credential_source") or "none"),
            "detail": sanitize_integration_error(val_err or "Push configuration valid", fallback="Push configuration check completed"),
        }

    if provider == "twilio":
        from .sms.twilio_service import validate_twilio_credentials

        dry_run = _env_bool(source, "TWILIO_DRY_RUN", False)
        test_mode = _env_bool(source, "TWILIO_TEST_MODE", False)
        res = validate_twilio_credentials(
            dry_run=dry_run,
            test_mode=test_mode,
            env=source,
        )
        mode = str(res.get("mode") or "live").lower()
        cred_valid = bool(res.get("credentials_valid"))
        val_err = res.get("validation_error")
        sim_mode = mode in {"dry_run", "test"}
        if cred_valid and not sim_mode:
            readiness = "CONFIGURED"
        elif cred_valid and sim_mode:
            readiness = "TEST_MODE"
        elif res.get("account_sid_configured") or res.get("auth_token_configured") or val_err:
            readiness = "MISCONFIGURED" if res.get("account_sid_configured") else "UNCONFIGURED"
        else:
            readiness = "UNCONFIGURED"
        return {
            "config_ready": cred_valid,
            "config_readiness": readiness,
            "simulation_mode": sim_mode,
            "credential_source": "environment_secret",
            "detail": sanitize_integration_error(val_err or f"Twilio SMS configured (mode={mode})", fallback="Twilio SMS configuration check completed"),
        }

    if provider == "sendgrid":
        from .notification_services import validate_sendgrid_credentials

        test_mode = _env_bool(source, "SENDGRID_TEST_MODE", False)
        res = validate_sendgrid_credentials(
            api_key=source.get("SENDGRID_API_KEY"),
            from_email=source.get("SENDGRID_FROM_EMAIL") or source.get("SMTP_FROM_EMAIL"),
            test_mode=test_mode,
        )
        cred_valid = bool(res.get("credentials_valid"))
        val_err = res.get("validation_error")
        sim_mode = bool(res.get("test_mode"))
        if cred_valid and not sim_mode:
            readiness = "CONFIGURED"
        elif cred_valid and sim_mode:
            readiness = "TEST_MODE"
        elif res.get("api_key_configured") or val_err:
            readiness = "MISCONFIGURED" if res.get("api_key_configured") else "UNCONFIGURED"
        else:
            readiness = "UNCONFIGURED"
        return {
            "config_ready": cred_valid,
            "config_readiness": readiness,
            "simulation_mode": sim_mode,
            "credential_source": "environment_secret",
            "detail": sanitize_integration_error(val_err or "SendGrid email configured", fallback="SendGrid configuration check completed"),
        }

    if provider == "google_maps":
        from .google_maps_client import validate_google_maps_credentials

        res = validate_google_maps_credentials(env=source, strict=False)
        cred_valid = bool(res.get("valid"))
        key_present = bool(res.get("key_present"))
        reason_code = str(res.get("reason_code") or "")
        if cred_valid:
            readiness = "CONFIGURED"
        elif key_present:
            readiness = "MISCONFIGURED"
        else:
            readiness = "UNCONFIGURED"
        return {
            "config_ready": cred_valid,
            "config_readiness": readiness,
            "simulation_mode": False,
            "credential_source": str(res.get("credential_source") or "environment_secret"),
            "detail": sanitize_integration_error(reason_code or "Google Maps configuration check completed", fallback="Google Maps configuration check completed"),
        }

    raise ValueError(f"Unsupported provider: {provider}")


def _read_provider_telemetry(redis_client: Any, provider: str) -> dict[str, Any]:
    """Read circuit-breaker, quota-pressure, timeout, and terminal failure counters from Redis."""
    retry_cls = _PROVIDER_RETRY_CLASSES.get(provider, provider)
    timeout_count = _read_redis_int(redis_client, f"metrics:provider_timeouts_by_provider:{provider}")
    terminal_count = _read_redis_int(redis_client, f"metrics:integration_retry_terminal_total:{retry_cls}")

    if provider == "google_maps":
        circuit_raw = (
            _read_redis_str(redis_client, "cb:state:gmaps")
            or _read_redis_str(redis_client, "metrics:provider_health_circuit:google_maps")
            or "CLOSED"
        )
        circuit_failures = _read_redis_int(redis_client, "cb:failures:gmaps")
        quota_pressure = _read_redis_str(redis_client, "metrics:maps_quota_pressure_active") == "1"
    else:
        circuit_raw = (
            _read_redis_str(redis_client, f"cb:state:{provider}")
            or _read_redis_str(redis_client, f"metrics:provider_health_circuit:{provider}")
            or "CLOSED"
        )
        circuit_failures = _read_redis_int(redis_client, f"cb:failures:{provider}")
        quota_pressure = False

    circuit_state = circuit_raw.upper() if circuit_raw.upper() in {"CLOSED", "HALF_OPEN", "OPEN"} else "CLOSED"
    return {
        "circuit_state": circuit_state,
        "circuit_failure_count": circuit_failures,
        "timeout_count": timeout_count,
        "terminal_failure_count": terminal_count,
        "quota_pressure_active": quota_pressure,
    }


def record_provider_circuit_state(
    redis_client: Any,
    *,
    provider: str,
    circuit_state: str,
    ttl_seconds: int = 120,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Record circuit breaker transition for health checks and monitoring."""
    norm_prov = normalize_health_provider(provider)
    norm_state = str(circuit_state or "").strip().upper()
    if norm_state not in {"CLOSED", "HALF_OPEN", "OPEN"}:
        raise ValueError("circuit_state must be one of CLOSED, HALF_OPEN, OPEN.")
    ttl = max(1, int(ttl_seconds or 60))
    resolved_corr = _resolve_correlation_id(correlation_id)

    key = "cb:state:gmaps" if norm_prov == "google_maps" else f"cb:state:{norm_prov}"
    if redis_client is not None:
        try:
            if norm_state == "CLOSED":
                if hasattr(redis_client, "delete"):
                    redis_client.delete(key)
                else:
                    redis_client.setex(key, ttl, "CLOSED")
            else:
                if hasattr(redis_client, "setex"):
                    redis_client.setex(key, ttl, norm_state)
                else:
                    redis_client.set(key, norm_state, ex=ttl)
        except Exception:
            pass

    logger.info(
        "Recorded provider circuit state: provider=%s circuit_state=%s",
        norm_prov,
        norm_state,
        extra={
            "provider": norm_prov,
            "circuit_state": norm_state,
            "tenant_id": tenant_id,
            "correlation_id": resolved_corr,
        },
    )
    return {
        "provider": norm_prov,
        "circuit_state": norm_state,
        "ttl_seconds": ttl,
        "correlation_id": resolved_corr,
    }


def _evaluate_optional_probe(
    provider: str,
    probe_fn: Callable[[], Any] | None,
) -> dict[str, Any] | None:
    """Safely invoke an injected non-destructive readiness probe callback if supplied."""
    if probe_fn is None:
        return None
    try:
        res = probe_fn()
    except Exception as exc:
        return {
            "available": False,
            "degraded": False,
            "reason": sanitize_integration_error(
                f"Live probe failed ({type(exc).__name__})",
                fallback="Live provider readiness probe failed",
            ),
        }

    if isinstance(res, bool):
        return {
            "available": res,
            "degraded": False,
            "reason": "Live probe healthy" if res else "Live probe reported unavailable",
        }
    if isinstance(res, dict):
        state_val = str(res.get("state") or "").strip().upper()
        degraded = bool(res.get("degraded")) or state_val == "DEGRADED"
        if state_val == "UNAVAILABLE":
            available = False
        elif "available" in res:
            available = bool(res["available"])
        else:
            available = state_val != "UNAVAILABLE"
        return {
            "available": available,
            "degraded": degraded,
            "reason": sanitize_integration_error(
                res.get("reason") or ("Live probe healthy" if available else "Live probe reported failure"),
                fallback="Live probe completed",
            ),
        }
    return {"available": bool(res), "degraded": False, "reason": "Live probe completed"}


def _record_health_telemetry(
    redis_client: Any,
    *,
    provider: str,
    state: str,
    config_ready: bool,
    live_available: bool,
) -> None:
    """Publish provider health gauges/counters to Redis and runtime MetricsCollector."""
    code = PROVIDER_HEALTH_STATE_CODES.get(state, 0)
    if redis_client is not None:
        try:
            redis_client.incr("metrics:provider_health_checks_total")
            if hasattr(redis_client, "setex"):
                redis_client.setex(f"metrics:provider_health_state:{provider}", 300, state)
                redis_client.setex(f"metrics:provider_health_state_code:{provider}", 300, str(code))
            else:
                redis_client.set(f"metrics:provider_health_state:{provider}", state)
                redis_client.set(f"metrics:provider_health_state_code:{provider}", str(code))
            if state == "DEGRADED":
                redis_client.incr("metrics:provider_health_degraded_total")
            elif state == "UNAVAILABLE":
                redis_client.incr("metrics:provider_health_unavailable_total")
        except Exception:
            pass

    try:
        from ..runtime.metrics import runtime_metrics_collector

        runtime_metrics_collector.record_provider_health(
            provider=provider,
            state=state,
            config_ready=config_ready,
            live_available=live_available,
        )
    except Exception:
        pass


def check_provider_health(
    provider: str,
    *,
    redis_client: Any = None,
    env: Mapping[str, str] | None = None,
    live_probe: Callable[[], Any] | None = None,
    timeout_degraded_threshold: int = DEFAULT_TIMEOUT_DEGRADED_THRESHOLD,
    terminal_degraded_threshold: int = DEFAULT_TERMINAL_DEGRADED_THRESHOLD,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """
    Evaluate non-destructive configuration readiness and live availability for one provider.
    Distinguishes config_readiness (CONFIGURED/TEST_MODE/MISCONFIGURED/UNCONFIGURED)
    from live_availability (AVAILABLE/DEGRADED/UNAVAILABLE) and overall state (READY/DEGRADED/UNAVAILABLE).
    """
    norm_prov = normalize_health_provider(provider)
    resolved_corr = _resolve_correlation_id(correlation_id)

    cfg_eval = _evaluate_provider_config(norm_prov, env=env)
    telemetry = _read_provider_telemetry(redis_client, norm_prov)
    probe_eval = _evaluate_optional_probe(norm_prov, live_probe)

    config_ready = bool(cfg_eval["config_ready"])
    config_readiness = cfg_eval["config_readiness"]
    simulation_mode = bool(cfg_eval["simulation_mode"])
    circuit_state = telemetry["circuit_state"]
    degraded_reasons: list[str] = []

    if not config_ready:
        state = "UNAVAILABLE"
        live_available = False
        live_availability = "UNAVAILABLE"
        reason = cfg_eval["detail"]
    elif probe_eval is not None and not probe_eval["available"]:
        state = "UNAVAILABLE"
        live_available = False
        live_availability = "UNAVAILABLE"
        reason = probe_eval["reason"]
    else:
        if simulation_mode:
            degraded_reasons.append(f"simulation_mode:{config_readiness.lower()}")
        if circuit_state in {"OPEN", "HALF_OPEN"}:
            degraded_reasons.append(f"circuit_{circuit_state.lower()}")
        if telemetry["quota_pressure_active"]:
            degraded_reasons.append("quota_pressure_active")
        if telemetry["timeout_count"] >= max(1, int(timeout_degraded_threshold)):
            degraded_reasons.append("elevated_timeouts")
        if telemetry["terminal_failure_count"] >= max(1, int(terminal_degraded_threshold)):
            degraded_reasons.append("elevated_terminal_failures")
        if probe_eval is not None and probe_eval["degraded"]:
            degraded_reasons.append("live_probe_degraded")

        if degraded_reasons:
            state = "DEGRADED"
            live_available = circuit_state != "OPEN"
            live_availability = "DEGRADED"
            reason = f"Provider degraded: {', '.join(degraded_reasons)}"
        else:
            state = "READY"
            live_available = True
            live_availability = "AVAILABLE"
            reason = cfg_eval["detail"]

    _record_health_telemetry(
        redis_client,
        provider=norm_prov,
        state=state,
        config_ready=config_ready,
        live_available=live_available,
    )

    payload = {
        "provider": norm_prov,
        "channel": _PROVIDER_CHANNELS[norm_prov],
        "state": state,
        "state_code": PROVIDER_HEALTH_STATE_CODES[state],
        "config_ready": config_ready,
        "config_readiness": config_readiness,
        "live_available": live_available,
        "live_availability": live_availability,
        "circuit_state": circuit_state,
        "degraded": state == "DEGRADED",
        "unavailable": state == "UNAVAILABLE",
        "degraded_reasons": degraded_reasons,
        "unsafe_live_call_performed": False,
        "reason": sanitize_integration_error(reason, fallback="Provider health check completed"),
        "telemetry": telemetry,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    return _sanitize_health_payload(payload)


def _compute_aggregate_state(provider_results: dict[str, dict[str, Any]]) -> str:
    if not provider_results:
        return "UNAVAILABLE"
    states = [entry["state"] for entry in provider_results.values()]
    if len(states) == 1:
        return states[0]
    if all(s == "READY" for s in states):
        return "READY"
    if all(s == "UNAVAILABLE" for s in states):
        return "UNAVAILABLE"
    return "DEGRADED"


def check_all_providers_health(
    *,
    providers: list[str] | tuple[str, ...] | None = None,
    redis_client: Any = None,
    env: Mapping[str, str] | None = None,
    live_probes: Mapping[str, Callable[[], Any]] | None = None,
    timeout_degraded_threshold: int = DEFAULT_TIMEOUT_DEGRADED_THRESHOLD,
    terminal_degraded_threshold: int = DEFAULT_TERMINAL_DEGRADED_THRESHOLD,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Evaluate health & readiness across all configured FieldOps external providers."""
    resolved_corr = _resolve_correlation_id(correlation_id)
    target_list = (
        [normalize_health_provider(p) for p in providers]
        if providers is not None
        else list(SUPPORTED_HEALTH_PROVIDERS)
    )
    probes = live_probes or {}

    results: dict[str, dict[str, Any]] = {}
    for prov in target_list:
        results[prov] = check_provider_health(
            prov,
            redis_client=redis_client,
            env=env,
            live_probe=probes.get(prov),
            timeout_degraded_threshold=timeout_degraded_threshold,
            terminal_degraded_threshold=terminal_degraded_threshold,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=resolved_corr,
        )

    overall_state = _compute_aggregate_state(results)
    counts = {
        "ready": sum(1 for item in results.values() if item["state"] == "READY"),
        "degraded": sum(1 for item in results.values() if item["state"] == "DEGRADED"),
        "unavailable": sum(1 for item in results.values() if item["state"] == "UNAVAILABLE"),
    }

    report = {
        "status": "ENABLED",
        "health_states": list(PROVIDER_HEALTH_STATES),
        "overall_state": overall_state,
        "config_ready_count": sum(1 for item in results.values() if item["config_ready"]),
        "live_available_count": sum(1 for item in results.values() if item["live_available"]),
        "counts": counts,
        "providers": results,
        "unsafe_live_calls_performed": False,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    return _sanitize_health_payload(report)


def format_provider_health_prometheus(report: Mapping[str, Any]) -> str:
    """Format a provider health report into Prometheus text exposition metrics."""
    lines = [
        "# HELP fieldops_provider_health_state Provider health state (2=READY, 1=DEGRADED, 0=UNAVAILABLE)",
        "# TYPE fieldops_provider_health_state gauge",
        "# HELP fieldops_provider_config_ready Provider configuration readiness flag (1=ready, 0=not ready)",
        "# TYPE fieldops_provider_config_ready gauge",
        "# HELP fieldops_provider_live_available Provider live availability flag (1=available, 0=unavailable)",
        "# TYPE fieldops_provider_live_available gauge",
    ]
    providers = report.get("providers") or {}
    for prov, entry in providers.items():
        if not isinstance(entry, Mapping):
            continue
        code = int(entry.get("state_code", PROVIDER_HEALTH_STATE_CODES.get(str(entry.get("state")), 0)))
        cfg_flag = 1 if entry.get("config_ready") else 0
        live_flag = 1 if entry.get("live_available") else 0
        circuit = str(entry.get("circuit_state") or "CLOSED")
        lines.append(
            f'fieldops_provider_health_state{{provider="{prov}",circuit_state="{circuit}"}} {code}'
        )
        lines.append(
            f'fieldops_provider_config_ready{{provider="{prov}"}} {cfg_flag}'
        )
        lines.append(
            f'fieldops_provider_live_available{{provider="{prov}"}} {live_flag}'
        )
    return "\n".join(lines) + "\n"


def get_provider_health_status() -> dict[str, Any]:
    """Return canonical status contract for Add provider health checks."""
    return {
        "status": DEFAULT_PROVIDER_HEALTH_CONFIG["status"],
        "health_states": list(PROVIDER_HEALTH_STATES),
    }


def get_provider_health_config(
    *,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return operational configuration for provider health checks."""
    resolved_corr = _resolve_correlation_id(correlation_id)
    return {
        "status": "ENABLED",
        "health_states": list(PROVIDER_HEALTH_STATES),
        "providers": list(SUPPORTED_HEALTH_PROVIDERS),
        "distinguishes_config_vs_live": True,
        "non_destructive_checks_only": True,
        "tracks_degraded_and_open_circuit": True,
        "monitoring_formats": ["json", "prometheus", "redis_gauges", "runtime_metrics"],
        "timeout_degraded_threshold": DEFAULT_TIMEOUT_DEGRADED_THRESHOLD,
        "terminal_degraded_threshold": DEFAULT_TERMINAL_DEGRADED_THRESHOLD,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_provider_health_status(),
    }


def add_provider_health_checks(
    *,
    provider: str | None = None,
    redis_client: Any = None,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add provider health checks.
    Expected Output (JSON):
    {
        "status": "ENABLED",
        "health_states": ["READY", "DEGRADED", "UNAVAILABLE"]
    }
    """
    if provider is not None:
        normalize_health_provider(provider)

    if (
        not run_checks
        and provider is None
        and redis_client is None
        and env is None
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return get_provider_health_status()

    report = check_all_providers_health(
        providers=[provider] if provider is not None else None,
        redis_client=redis_client,
        env=env,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        **report,
        "config": get_provider_health_config(
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=report["correlation_id"],
        ),
    }


AddProviderHealthChecks = add_provider_health_checks
Add_provider_health_checks = add_provider_health_checks
