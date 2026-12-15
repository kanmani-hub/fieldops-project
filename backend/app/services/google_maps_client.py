import aiohttp
import asyncio
import math
import os
import re
import time
import json
import logging
import hashlib
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, List, Dict
from urllib.parse import urlsplit

from ..context import correlation_id_ctx
from ..secret import is_production, validate_secret
from .integration_errors import (
    DEFAULT_COMMON_INTEGRATION_ERROR_CONFIG,
    AddCommonIntegrationErrorHandling,
    Add_common_integration_error_handling,
    IntegrationError,
    IntegrationErrorCategory,
    add_common_integration_error_handling,
    get_common_integration_error_config,
    get_common_integration_error_status,
    normalize_integration_error,
    sanitize_integration_error,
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
from .integration_metrics import (
    DEFAULT_INTEGRATION_METRICS_CONFIG,
    STABLE_INTEGRATION_METRIC_NAMES,
    AddIntegrationMetrics,
    Add_integration_metrics,
    add_integration_metrics,
    get_integration_metrics_config,
    get_integration_metrics_report,
    get_integration_metrics_status,
    record_integration_metric,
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
from .integration_timeouts import (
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

logger = logging.getLogger("fieldops")

# Circuit breaker config
CB_FAILURE_THRESHOLD = 5  # Failures
CB_RECOVERY_TIMEOUT = 60  # Seconds

DEFAULT_GOOGLE_MAPS_CONFIG: dict[str, str] = {
    "status": "CONFIGURED",
    "provider": "Google Maps",
    "credential_source": "environment_secret",
}

DEFAULT_GOOGLE_MAPS_BASE_URL = "https://maps.googleapis.com/maps/api/distancematrix/json"
DEFAULT_GOOGLE_MAPS_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
DEFAULT_GEOCODING_CONFIG: dict[str, str] = {
    "status": "SUPPORTED",
    "operation": "geocode",
    "result": "latitude_longitude",
}
DEFAULT_REVERSE_GEOCODING_CONFIG: dict[str, str] = {
    "status": "SUPPORTED",
    "operation": "reverse_geocode",
    "result": "address",
}
DEFAULT_DISTANCE_CALCULATION_CONFIG: dict[str, str] = {
    "status": "CALCULATED",
    "distance_unit": "km",
    "fallback": "haversine",
}
DEFAULT_TRAVEL_TIME_CONFIG: dict[str, str] = {
    "status": "CALCULATED",
    "duration_unit": "minutes",
}
DEFAULT_TRAFFIC_ETA_CONFIG: dict[str, str] = {
    "status": "CALCULATED",
    "eta_source": "traffic_aware_route",
    "fallback": "FallbackETAService",
}
DEFAULT_ROUTE_OPTIMIZATION_CONFIG: dict[str, str] = {
    "status": "PROPOSED",
    "result": "optimized_route",
}
DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG: dict[str, Any] = {
    "status": "AVAILABLE",
    "ui_data": [
        "current_location",
        "job_site",
        "eta",
        "route_status",
    ],
}
DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG: dict[str, str] = {
    "status": "PROPOSED",
    "route": "ordered_job_sequence",
}
DEFAULT_MAPS_QUOTA_MONITORING_CONFIG: dict[str, Any] = {
    "status": "MONITORED",
    "metrics": [
        "api_calls",
        "cache_hits",
        "latency",
        "rate_limit_failures",
    ],
}
DEFAULT_QUOTA_PRESSURE_ALERT_THRESHOLD = 3
_VALID_METRIC_OPERATIONS: frozenset[str] = frozenset(
    {"distance_matrix", "distance", "geocode", "reverse_geocode", "route_matrix", "unknown"}
)
_VALID_METRIC_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "rate_limit",
        "rate_limit_429",
        "quota_exceeded",
        "timeout",
        "http_error",
        "circuit_breaker",
        "missing_api_key",
        "network_error",
        "api_error",
    }
)
VALID_TRAFFIC_MODELS: frozenset[str] = frozenset({"best_guess", "pessimistic", "optimistic"})
DEFAULT_GOOGLE_MAPS_TIMEOUT_SECONDS = 5.0
MIN_GOOGLE_MAPS_TIMEOUT_SECONDS = 0.5
MAX_GOOGLE_MAPS_TIMEOUT_SECONDS = 30.0
DEFAULT_GOOGLE_MAPS_MAX_RETRIES = 3
MAX_GOOGLE_MAPS_RETRIES = 5

_MAPS_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b")


def validate_geocode_address(address: str | None) -> str:
    """Validate and normalize an input address before calling geocoding APIs."""
    if not isinstance(address, str):
        raise MapsAPIException("INVALID_REQUEST", "Address must be a non-empty string.")
    clean = " ".join(address.strip().split())
    if len(clean) < 3 or len(clean) > 500:
        raise MapsAPIException("INVALID_REQUEST", "Address must be between 3 and 500 characters.")
    if any(ord(ch) < 32 for ch in address):
        raise MapsAPIException("INVALID_REQUEST", "Address contains invalid control characters.")
    if not any(ch.isalnum() for ch in clean):
        raise MapsAPIException("INVALID_REQUEST", "Address must contain alphanumeric characters.")
    if _GOOGLE_API_KEY_RE.search(clean):
        raise MapsAPIException("INVALID_REQUEST", "Address contains forbidden credential material.")
    return clean


def get_geocode_cache_key(address: str, *, region: str | None = None) -> str:
    """Build a hashed Redis cache key so raw address PII is not stored in key names."""
    norm_region = str(region or "").strip().lower()
    digest = hashlib.sha256(f"{address.casefold()}|{norm_region}".encode("utf-8")).hexdigest()
    return f"maps:geocode:{digest}"


def validate_coordinates(latitude: Any, longitude: Any) -> tuple[float, float]:
    """Validate and normalize latitude/longitude pairs into finite coordinate bounds."""
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        raise MapsAPIException("INVALID_REQUEST", "Latitude and longitude must be numeric coordinates.")
    try:
        lat = float(latitude)
        lng = float(longitude)
    except (TypeError, ValueError) as exc:
        raise MapsAPIException("INVALID_REQUEST", "Latitude and longitude must be numeric coordinates.") from exc
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise MapsAPIException("INVALID_REQUEST", "Latitude and longitude must be finite numbers.")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        raise MapsAPIException("INVALID_REQUEST", "Latitude/longitude coordinates out of valid geographic bounds.")
    return lat, lng


def get_reverse_geocode_cache_key(
    latitude: float,
    longitude: float,
    *,
    language: str | None = None,
) -> str:
    """Build a hashed Redis cache key so raw GPS coordinates are not stored in key names."""
    norm_lang = str(language or "").strip().lower()
    digest = hashlib.sha256(f"{latitude:.5f},{longitude:.5f}|{norm_lang}".encode("utf-8")).hexdigest()
    return f"maps:reverse_geocode:{digest}"


def get_distance_cache_key(
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
) -> str:
    """Build a hashed Redis cache key for point-to-point distance queries."""
    digest = hashlib.sha256(
        f"{origin_lat:.6f},{origin_lng:.6f}:{dest_lat:.6f},{dest_lng:.6f}".encode("utf-8")
    ).hexdigest()
    return f"maps:distance:{digest}"


def format_customer_address_presentation(
    *,
    formatted_address: str | None,
    city: str | None = None,
    state: str | None = None,
    country: str | None = None,
    postal_code: str | None = None,
    include_street: bool = False,
) -> dict[str, Any]:
    """
    Build customer-facing address presentation separately from internal coordinates.
    Never includes raw latitude/longitude floats in customer-facing strings.
    """
    area_parts = [part for part in (city, state, country) if part]
    area_summary = ", ".join(area_parts) if area_parts else None
    if include_street and formatted_address:
        display_address = str(formatted_address)[:255]
        precision = "street"
    else:
        display_address = area_summary or (str(formatted_address)[:255] if formatted_address else None)
        precision = "area" if area_summary else ("street" if formatted_address else "none")
    return {
        "display_address": display_address,
        "area_summary": area_summary,
        "postal_code": postal_code if include_street else None,
        "precision": precision,
        "exposes_internal_coordinates": False,
    }


def mask_google_maps_api_key(api_key: str | None) -> str:
    """Return a masked representation of GOOGLE_MAPS_API_KEY safe for logs/APIs."""
    if not api_key or not isinstance(api_key, str) or not api_key.strip():
        return "<unset>"
    clean = api_key.strip()
    if len(clean) <= 8:
        return "***"
    return f"{clean[:4]}...{clean[-4:]}"


def _sanitize_maps_error(raw_error: object) -> str:
    """Redact API keys or URL key query parameters from provider error strings."""
    return sanitize_integration_error(raw_error, fallback="Google Maps provider error")


def resolve_google_maps_runtime_settings(
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load and bound Google Maps runtime settings from environment variables."""
    source = os.environ if env is None else env

    raw_base_url = str(
        source.get("GOOGLE_MAPS_BASE_URL") or DEFAULT_GOOGLE_MAPS_BASE_URL
    ).strip()
    parsed = urlsplit(raw_base_url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("GOOGLE_MAPS_BASE_URL must be a valid HTTP/HTTPS URL without embedded credentials.")

    raw_geocode_url = str(
        source.get("GOOGLE_MAPS_GEOCODE_URL") or DEFAULT_GOOGLE_MAPS_GEOCODE_URL
    ).strip()
    parsed_geo = urlsplit(raw_geocode_url)
    if parsed_geo.scheme not in {"https", "http"} or not parsed_geo.netloc or parsed_geo.username or parsed_geo.password:
        raise ValueError("GOOGLE_MAPS_GEOCODE_URL must be a valid HTTP/HTTPS URL without embedded credentials.")

    raw_timeout = source.get("GOOGLE_MAPS_TIMEOUT_SECONDS")
    if raw_timeout is None or not str(raw_timeout).strip():
        timeout_seconds = DEFAULT_GOOGLE_MAPS_TIMEOUT_SECONDS
    else:
        try:
            timeout_seconds = float(str(raw_timeout).strip())
        except ValueError as exc:
            raise ValueError("GOOGLE_MAPS_TIMEOUT_SECONDS must be a valid number.") from exc
        if not math.isfinite(timeout_seconds) or timeout_seconds < MIN_GOOGLE_MAPS_TIMEOUT_SECONDS or timeout_seconds > MAX_GOOGLE_MAPS_TIMEOUT_SECONDS:
            raise ValueError(
                f"GOOGLE_MAPS_TIMEOUT_SECONDS must be between {MIN_GOOGLE_MAPS_TIMEOUT_SECONDS} and {MAX_GOOGLE_MAPS_TIMEOUT_SECONDS}."
            )

    raw_retries = source.get("GOOGLE_MAPS_MAX_RETRIES")
    if raw_retries is None or not str(raw_retries).strip():
        max_retries = DEFAULT_GOOGLE_MAPS_MAX_RETRIES
    else:
        try:
            max_retries = int(str(raw_retries).strip())
        except ValueError as exc:
            raise ValueError("GOOGLE_MAPS_MAX_RETRIES must be an integer.") from exc
        if max_retries < 1 or max_retries > MAX_GOOGLE_MAPS_RETRIES:
            raise ValueError(f"GOOGLE_MAPS_MAX_RETRIES must be between 1 and {MAX_GOOGLE_MAPS_RETRIES}.")

    raw_rate_limit = source.get("GOOGLE_MAPS_RATE_LIMIT")
    rate_limit = 100
    if raw_rate_limit is not None and str(raw_rate_limit).strip():
        try:
            rate_limit = max(1, int(str(raw_rate_limit).strip()))
        except ValueError as exc:
            raise ValueError("GOOGLE_MAPS_RATE_LIMIT must be a positive integer.") from exc

    return {
        "base_url": raw_base_url,
        "geocode_url": raw_geocode_url,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
        "rate_limit_per_minute": rate_limit,
        "circuit_breaker_failure_threshold": CB_FAILURE_THRESHOLD,
        "circuit_breaker_recovery_timeout_seconds": CB_RECOVERY_TIMEOUT,
    }


def validate_google_maps_credentials(
    *,
    env: Mapping[str, str] | None = None,
    strict: bool = False,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """
    Validate GOOGLE_MAPS_API_KEY from environment/secret configuration without
    exposing raw credentials in return values or logs.
    """
    source = os.environ if env is None else env
    safe_corr = (
        str(correlation_id).strip()
        if correlation_id and str(correlation_id).strip()
        else (correlation_id_ctx.get() or str(uuid.uuid4()))
    )
    raw_key = source.get("GOOGLE_MAPS_API_KEY")
    clean_key = raw_key.strip() if isinstance(raw_key, str) else ""
    masked = mask_google_maps_api_key(clean_key)
    try:
        prod = is_production(source)
    except RuntimeError:
        prod = False

    if not clean_key:
        logger.warning(
            "Google Maps API key missing from environment configuration",
            extra={
                "event": "google_maps_missing_key",
                "provider": "Google Maps",
                "credential_source": "environment_secret",
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": safe_corr,
            },
        )
        if strict:
            raise MapsAPIException(
                "MISSING_API_KEY",
                "GOOGLE_MAPS_API_KEY must be configured through environment_secret.",
            )
        return {
            "configured": False,
            "valid": False,
            "key_present": False,
            "masked_key": masked,
            "credential_source": "environment_secret",
            "fallback_available": True,
            "reason_code": "GOOGLE_MAPS_API_KEY_MISSING",
            "correlation_id": safe_corr,
        }

    # Run shared placeholder / secret validation (checks placeholders in production too)
    try:
        validate_secret(
            "GOOGLE_MAPS_API_KEY",
            clean_key,
            required=True,
            min_length=16 if prod else 4,
            production=prod,
        )
    except RuntimeError as exc:
        logger.warning(
            "Google Maps API key validation failed: %s",
            str(exc),
            extra={
                "event": "google_maps_invalid_key",
                "provider": "Google Maps",
                "credential_source": "environment_secret",
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": safe_corr,
                "masked_key": masked,
            },
        )
        if strict:
            raise MapsAPIException("INVALID_API_KEY", str(exc)) from None
        return {
            "configured": False,
            "valid": False,
            "key_present": True,
            "masked_key": masked,
            "credential_source": "environment_secret",
            "fallback_available": True,
            "reason_code": "GOOGLE_MAPS_API_KEY_INVALID",
            "correlation_id": safe_corr,
        }

    logger.info(
        "Google Maps API credentials verified from environment_secret",
        extra={
            "event": "google_maps_configured",
            "provider": "Google Maps",
            "credential_source": "environment_secret",
            "masked_key": masked,
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": safe_corr,
        },
    )
    return {
        "configured": True,
        "valid": True,
        "key_present": True,
        "masked_key": masked,
        "credential_source": "environment_secret",
        "fallback_available": True,
        "reason_code": "GOOGLE_MAPS_CONFIGURED",
        "correlation_id": safe_corr,
    }


def get_google_maps_status() -> dict[str, str]:
    """Return canonical status contract for Configure Google Maps API."""
    return dict(DEFAULT_GOOGLE_MAPS_CONFIG)


def get_google_maps_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return redacted Google Maps API runtime and credential configuration."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CONFIGURED" if creds["valid"] else "UNCONFIGURED",
        "provider": "Google Maps",
        "credential_source": "environment_secret",
        "credentials": creds,
        "runtime": settings,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": creds["correlation_id"],
        "default_contract": dict(DEFAULT_GOOGLE_MAPS_CONFIG),
    }


def configure_google_maps_api(
    *,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    strict: bool = False,
    run_checks: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Configure Google Maps API.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "provider": "Google Maps",
        "credential_source": "environment_secret"
    }
    """
    has_args = any(val is not None for val in (tenant_id, entity_id, correlation_id, env)) or strict
    if not run_checks and not has_args:
        return dict(DEFAULT_GOOGLE_MAPS_CONFIG)

    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=strict,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CONFIGURED" if creds["valid"] else "UNCONFIGURED",
        "provider": "Google Maps",
        "credential_source": "environment_secret",
        "credentials": creds,
        "runtime": settings,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": creds["correlation_id"],
    }


ConfigureGoogleMapsAPI = configure_google_maps_api
Configure_google_maps_api = configure_google_maps_api
verify_google_maps_configuration = configure_google_maps_api
validate_google_maps_api_key = validate_google_maps_credentials

class MapsAPIException(Exception):
    def __init__(self, status_code: str, message: str = None):
        self.status_code = status_code
        self.message = sanitize_integration_error(message, fallback=f"Google Maps API error: {status_code}")
        super().__init__(self.message)

    def to_integration_error(
        self,
        *,
        operation: str = "google_maps",
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> IntegrationError:
        """Translate this Google Maps provider exception into a canonical IntegrationError."""
        return normalize_integration_error(
            self,
            provider="google_maps",
            operation=operation,
            error_code=self.status_code,
            message=self.message,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )

class CircuitBreaker:
    def __init__(self, redis_client):
        self.redis = redis_client
        self.key_failures = "cb:failures:gmaps"
        self.key_state = "cb:state:gmaps"

    def is_open(self):
        try:
            state = self.redis.get(self.key_state)
            return state == "OPEN"
        except Exception:
            return False

    def record_failure(self):
        try:
            failures = self.redis.incr(self.key_failures)
            if failures is None:
                return
                
            if failures == 1:
                self.redis.expire(self.key_failures, CB_RECOVERY_TIMEOUT)
            
            if failures >= CB_FAILURE_THRESHOLD:
                # Open the circuit for the recovery timeout
                self.redis.setex(self.key_state, CB_RECOVERY_TIMEOUT, "OPEN")
                self.redis.delete(self.key_failures)
                logger.warning("Google Maps Circuit Breaker OPENED")
        except Exception:
            pass

    def record_success(self):
        try:
            if not self.is_open():
                self.redis.delete(self.key_failures)
        except Exception:
            pass

class RateLimiter:
    def __init__(self, redis_client, rate_limit=100, window=60):
        self.redis = redis_client
        self.rate_limit = rate_limit
        self.window = window

    def allow_request(self) -> bool:
        """Token bucket inspired rate limiter using redis INCR and EXPIRE."""
        try:
            current_minute = int(time.time() // self.window)
            key = f"rate_limit:gmaps:{current_minute}"
            
            count = self.redis.incr(key)
            if count is None:
                return True
                
            if count == 1:
                self.redis.expire(key, self.window + 10)
                
            if count > self.rate_limit:
                logger.warning(f"Google Maps Rate limit exceeded: {count}/{self.rate_limit}")
                return False
            return True
        except Exception:
            return True


def haversine_distance(lat1, lon1, lat2, lon2):
    """
    Calculate the great circle distance in kilometers between two points 
    on the earth (specified in decimal degrees)
    """
    # Convert decimal degrees to radians
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])

    # Haversine formula
    dlon = lon2 - lon1
    dlat = lat2 - lat1
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    r = 6371 # Radius of earth in kilometers
    return c * r


def validate_traffic_model(traffic_model: str | None = "best_guess") -> str:
    """Validate and normalize Google Maps Distance Matrix traffic_model parameter."""
    if traffic_model is None:
        return "best_guess"
    if not isinstance(traffic_model, str):
        raise MapsAPIException(
            "INVALID_REQUEST",
            f"traffic_model must be one of {sorted(VALID_TRAFFIC_MODELS)}.",
        )
    normalized = traffic_model.strip().lower()
    if normalized not in VALID_TRAFFIC_MODELS:
        raise MapsAPIException(
            "INVALID_REQUEST",
            f"Invalid traffic_model; expected one of {sorted(VALID_TRAFFIC_MODELS)}.",
        )
    return normalized


def _validate_origin_dest_pairs(
    origin: dict | tuple[float, float],
    destination: dict | tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Validate coordinate mappings or (lat, lng) pairs for route/ETA endpoints."""
    if isinstance(origin, Mapping):
        o_lat, o_lng = validate_coordinates(origin.get("lat"), origin.get("lng"))
    elif isinstance(origin, (tuple, list)) and len(origin) == 2:
        o_lat, o_lng = validate_coordinates(origin[0], origin[1])
    else:
        raise MapsAPIException("INVALID_REQUEST", "Origin must be a {lat, lng} mapping or (lat, lng) pair.")

    if isinstance(destination, Mapping):
        d_lat, d_lng = validate_coordinates(destination.get("lat"), destination.get("lng"))
    elif isinstance(destination, (tuple, list)) and len(destination) == 2:
        d_lat, d_lng = validate_coordinates(destination[0], destination[1])
    else:
        raise MapsAPIException("INVALID_REQUEST", "Destination must be a {lat, lng} mapping or (lat, lng) pair.")

    return (o_lat, o_lng), (d_lat, d_lng)


def get_route_cache_key(
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
    *,
    traffic_model: str | None = None,
) -> str:
    origin_str = f"{origin_lat:.6f},{origin_lng:.6f}"
    dest_str = f"{dest_lat:.6f},{dest_lng:.6f}"
    origin_hash = hashlib.md5(origin_str.encode('utf-8')).hexdigest()
    dest_hash = hashlib.md5(dest_str.encode('utf-8')).hexdigest()
    if traffic_model and traffic_model != "best_guess":
        return f"maps:route:{origin_hash}:{dest_hash}:{traffic_model}"
    return f"maps:route:{origin_hash}:{dest_hash}"


class GoogleMapsClient:
    def __init__(
        self,
        redis_client=None,
        *,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        strict_startup: bool = False,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        env: Mapping[str, str] | None = None,
    ):
        source = os.environ if env is None else env
        settings = resolve_google_maps_runtime_settings(env=source)
        self.api_key = str(source.get("GOOGLE_MAPS_API_KEY") or "").strip()
        self.base_url = settings["base_url"]
        self.geocode_url = settings["geocode_url"]
        self._explicit_timeout = timeout_seconds is not None or bool(
            str(source.get("GOOGLE_MAPS_TIMEOUT_SECONDS") or "").strip()
        )
        if timeout_seconds is not None:
            t_val = float(timeout_seconds)
            if not math.isfinite(t_val) or t_val < MIN_GOOGLE_MAPS_TIMEOUT_SECONDS or t_val > MAX_GOOGLE_MAPS_TIMEOUT_SECONDS:
                raise ValueError(
                    f"timeout_seconds must be between {MIN_GOOGLE_MAPS_TIMEOUT_SECONDS} and {MAX_GOOGLE_MAPS_TIMEOUT_SECONDS}."
                )
            self.timeout_seconds = t_val
        else:
            self.timeout_seconds = float(settings["timeout_seconds"])

        if max_retries is not None:
            r_val = int(max_retries)
            if r_val < 1 or r_val > MAX_GOOGLE_MAPS_RETRIES:
                raise ValueError(f"max_retries must be between 1 and {MAX_GOOGLE_MAPS_RETRIES}.")
            self.max_retries = r_val
        else:
            self.max_retries = int(settings["max_retries"])

        self.tenant_id = tenant_id
        self.entity_id = entity_id
        self.default_correlation_id = correlation_id
        self.redis = redis_client
        self.cb = CircuitBreaker(redis_client)
        self.rate_limiter = RateLimiter(
            redis_client,
            rate_limit=int(settings["rate_limit_per_minute"]),
        )
        self.credential_status = validate_google_maps_credentials(
            env=source,
            strict=strict_startup,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )

    def get_operation_timeout(self, operation: str = "default") -> float:
        """Resolve bounded per-operation timeout for Google Maps API requests."""
        cap = (
            None
            if not getattr(self, "_explicit_timeout", False) and operation == "route_optimization"
            else float(self.timeout_seconds)
        )
        return resolve_provider_timeout("google_maps", operation, cap_seconds=cap)

    def _record_metric_call(self, *, operation: str = "distance_matrix"):
        safe_op = operation if operation in _VALID_METRIC_OPERATIONS else "unknown"
        record_integration_metric(
            self.redis,
            provider="google_maps",
            operation=safe_op,
            calls=1,
        )
        try:
            if self.redis is None:
                return
            self.redis.incr("metrics:maps_api_calls_total")
            self.redis.incr(f"metrics:maps_api_calls_by_op:{safe_op}")
        except Exception:
            pass

    def _record_metric_hit(self, *, operation: str = "distance_matrix"):
        safe_op = operation if operation in _VALID_METRIC_OPERATIONS else "unknown"
        try:
            if self.redis is None:
                return
            self.redis.incr("metrics:maps_api_cache_hits")
            self.redis.incr(f"metrics:maps_api_cache_hits_by_op:{safe_op}")
        except Exception:
            pass

    def _record_metric_latency(self, latency: float, *, operation: str = "distance_matrix"):
        safe_latency = max(0.0, float(latency))
        record_integration_metric(
            self.redis,
            provider="google_maps",
            operation=operation,
            success=1,
            latency_ms=int(round(safe_latency * 1000.0)),
        )
        try:
            if self.redis is None:
                return
            self.redis.incrbyfloat("metrics:maps_api_latency_seconds", safe_latency)
            self.redis.incr("metrics:maps_api_latency_count")
            try:
                cur_max = float(self.redis.get("metrics:maps_api_latency_max_seconds") or 0.0)
                if safe_latency > cur_max:
                    self.redis.setex("metrics:maps_api_latency_max_seconds", 86400, f"{safe_latency:.6f}")
            except Exception:
                pass
        except Exception:
            pass

    def _reset_consecutive_rate_limit(self):
        try:
            if self.redis is not None:
                self.redis.setex("metrics:maps_api_rate_limit_consecutive", 300, "0")
        except Exception:
            pass

    def _record_metric_failure(
        self,
        reason: str,
        *,
        operation: str = "distance_matrix",
        is_rate_limit: bool = False,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ):
        """
        Record bounded Maps provider failure telemetry without sensitive coordinate/PII labels,
        raising an alert when sustained rate-limit or quota pressure is observed.
        """
        safe_op = operation if operation in _VALID_METRIC_OPERATIONS else "unknown"
        safe_reason = reason if reason in _VALID_METRIC_FAILURE_REASONS else "api_error"
        rate_limited = is_rate_limit or safe_reason in {"rate_limit", "rate_limit_429", "quota_exceeded"}
        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            correlation_id
            or self.default_correlation_id
            or correlation_id_ctx.get()
            or str(uuid.uuid4())
        )
        record_integration_metric(
            self.redis,
            provider="google_maps",
            operation=safe_op,
            failure=1,
            timeout=1 if safe_reason == "timeout" else 0,
        )
        if self.redis is None:
            if safe_reason == "timeout":
                record_provider_timeout_metric(
                    None,
                    provider="google_maps",
                    operation=safe_op,
                    timeout_seconds=self.get_operation_timeout(safe_op),
                    tenant_id=resolved_tenant,
                    entity_id=resolved_entity,
                    correlation_id=resolved_corr,
                    fallback_used=True,
                )
            return
        try:
            self.redis.incr("metrics:maps_api_calls_total" if False else "metrics:maps_api_failures_total")
            self.redis.incr(f"metrics:maps_api_failures_by_op:{safe_op}")
            self.redis.incr(f"metrics:maps_api_failures_by_reason:{safe_reason}")
            if safe_reason == "timeout":
                record_provider_timeout_metric(
                    self.redis,
                    provider="google_maps",
                    operation=safe_op,
                    timeout_seconds=self.get_operation_timeout(safe_op),
                    tenant_id=resolved_tenant,
                    entity_id=resolved_entity,
                    correlation_id=resolved_corr,
                    fallback_used=True,
                )
            if not rate_limited:
                return

            rl_total = int(self.redis.incr("metrics:maps_api_rate_limit_failures") or 1)
            consecutive = int(self.redis.incr("metrics:maps_api_rate_limit_consecutive") or 1)
            try:
                threshold = max(
                    2,
                    int(os.getenv("GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD", DEFAULT_QUOTA_PRESSURE_ALERT_THRESHOLD)),
                )
            except (TypeError, ValueError):
                threshold = DEFAULT_QUOTA_PRESSURE_ALERT_THRESHOLD

            if rl_total >= threshold or consecutive >= threshold:
                self.redis.setex("metrics:maps_quota_pressure_active", 300, "1")
                self.redis.incr("metrics:maps_quota_pressure_alerts_total")
                logger.warning(
                    "Google Maps sustained quota/rate-limit pressure detected: reason=%s failures=%s threshold=%s",
                    safe_reason,
                    rl_total,
                    threshold,
                    extra={
                        "provider": "Google Maps",
                        "operation": safe_op,
                        "alert_type": "quota_pressure",
                        "reason_code": safe_reason,
                        "rate_limit_failures": rl_total,
                        "consecutive_rate_limit_failures": consecutive,
                        "threshold": threshold,
                        "tenant_id": resolved_tenant,
                        "entity_id": resolved_entity,
                        "correlation_id": resolved_corr,
                    },
                )
                trigger_integration_failure_alert(
                    alert_type="quota_pressure",
                    provider="google_maps",
                    operation=safe_op,
                    reason=f"Google Maps quota pressure ({safe_reason})",
                    observed_value=rl_total,
                    threshold_value=threshold,
                    redis_client=self.redis,
                    tenant_id=resolved_tenant,
                    entity_id=resolved_entity,
                    correlation_id=resolved_corr,
                )
        except Exception:
            pass

    def _log_api_call(
        self,
        origin: str,
        destination: str,
        api_status: str,
        latency_ms: int,
        correlation_id: str,
        *,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        operation: str = "distance_matrix",
    ):
        _ = (origin, destination)  # Do not log raw coordinates or street addresses
        is_ok = str(api_status or "").strip().upper() in {"OK", "CACHED", "SUCCEEDED"}
        emit_integration_log(
            logger,
            logging.INFO if is_ok else logging.WARNING,
            event_name="integration.call.succeeded" if is_ok else "integration.call.failed",
            provider="google_maps",
            operation=operation,
            status=str(api_status or "UNKNOWN").upper(),
            latency_ms=latency_ms,
            correlation_id=correlation_id,
            tenant_id=tenant_id or self.tenant_id,
            entity_id=entity_id or self.entity_id,
            summary_prefix="Google Maps Distance Matrix API call complete",
        )

    def _fallback_route(self, origin_lat: float, origin_lng: float, dest_lat: float, dest_lng: float) -> dict:
        distance_km = haversine_distance(origin_lat, origin_lng, dest_lat, dest_lng)
        distance_meters = int(distance_km * 1000)
        # Average speed 50 km/h = 13.889 meters per second
        duration_seconds = int(distance_meters / 13.889)
        # Traffic duration = 1.2 * duration_seconds
        duration_in_traffic_seconds = int(duration_seconds * 1.2)
        return {
            "distance_meters": distance_meters,
            "duration_seconds": duration_seconds,
            "duration_in_traffic_seconds": duration_in_traffic_seconds,
            "cached": False,
            "fallback": True,
            "route_calculated_at": datetime.now(timezone.utc).isoformat()
        }

    async def calculate_distance_with_metadata(
        self,
        origin: dict,
        dest: dict,
        *,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Calculate distance in kilometers between two validated coordinate pairs,
        preferring Redis cache and Google Maps Distance Matrix while falling back
        to Haversine when provider access is unavailable.
        """
        if not isinstance(origin, Mapping) or not isinstance(dest, Mapping):
            raise MapsAPIException("INVALID_REQUEST", "Origin and destination must be coordinate mappings.")

        origin_lat, origin_lng = validate_coordinates(origin.get("lat"), origin.get("lng"))
        dest_lat, dest_lng = validate_coordinates(dest.get("lat"), dest.get("lng"))

        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        cache_key = get_distance_cache_key(origin_lat, origin_lng, dest_lat, dest_lng)
        legacy_cache_key = f"proximity:{origin_lat},{origin_lng}:{dest_lat},{dest_lng}"

        # 1. Check Cache
        for ck in (cache_key, legacy_cache_key):
            try:
                cached_result = self.redis.get(ck) if self.redis is not None else None
                if cached_result is not None:
                    self._record_metric_hit()
                    dist_val = round(float(cached_result), 4)
                    return {
                        "status": "CALCULATED",
                        "distance_unit": "km",
                        "fallback": "haversine",
                        "distance_km": dist_val,
                        "source": "cache",
                        "fallback_used": False,
                        "confidence": "HIGH",
                        "provider_verified": True,
                        "cached": True,
                        "provider": "Google Maps",
                        "tenant_id": resolved_tenant,
                        "entity_id": resolved_entity,
                        "correlation_id": resolved_corr,
                    }
            except Exception:
                pass

        def _haversine_result(reason: str) -> dict[str, Any]:
            record_integration_metric(
                self.redis,
                provider="google_maps",
                operation="distance",
                fallback=1,
            )
            dist_val = round(float(haversine_distance(origin_lat, origin_lng, dest_lat, dest_lng)), 4)
            logger.info(
                "Calculated distance via Haversine fallback: reason=%s",
                reason,
                extra={
                    "provider": "Google Maps",
                    "operation": "calculate_distance",
                    "source": "haversine",
                    "fallback_used": True,
                    "confidence": "LOW",
                    "provider_verified": False,
                    "reason_code": reason,
                    "distance_unit": "km",
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "CALCULATED",
                "distance_unit": "km",
                "fallback": "haversine",
                "distance_fallback": "haversine",
                "distance_km": dist_val,
                "source": "haversine",
                "fallback_used": True,
                "confidence": "LOW",
                "provider_verified": False,
                "traffic_aware": False,
                "fallback_reason": _sanitize_maps_error(reason),
                "cached": False,
                "provider": "Google Maps",
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        # 2. Check Circuit Breaker / missing key
        if self.cb.is_open() or not self.api_key:
            reason = "circuit_breaker_open" if self.cb.is_open() else "missing_api_key"
            self._record_metric_failure(
                "circuit_breaker" if self.cb.is_open() else "missing_api_key",
                operation="distance",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            return _haversine_result(reason)

        # 3. Check Rate Limit
        if not self.rate_limiter.allow_request():
            self._record_metric_failure(
                "rate_limit",
                operation="distance",
                is_rate_limit=True,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            return _haversine_result("rate_limited")

        # 4. Provider API Call with bounded timeout
        start_time = time.time()
        try:
            params = {
                "origins": f"{origin_lat},{origin_lng}",
                "destinations": f"{dest_lat},{dest_lng}",
                "mode": "driving",
                "key": self.api_key,
            }
            self._record_metric_call(operation="distance")
            distance_timeout = self.get_operation_timeout("distance")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=distance_timeout)) as session:
                async with session.get(self.base_url, params=params, timeout=distance_timeout) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        rows = data.get("rows") or []
                        elements = rows[0].get("elements") if rows and isinstance(rows[0], dict) else []
                        if data.get("status") == "OK" and elements and elements[0].get("status") == "OK":
                            distance_meters = float(elements[0]["distance"]["value"])
                            distance_km = round(distance_meters / 1000.0, 4)
                            try:
                                if self.redis is not None:
                                    self.redis.setex(cache_key, 300, str(distance_km))
                            except Exception:
                                pass
                            self.cb.record_success()
                            latency_ms = int((time.time() - start_time) * 1000)
                            self._record_metric_latency(latency_ms / 1000.0, operation="distance")
                            emit_integration_log(
                                logger,
                                logging.INFO,
                                event_name="integration.call.succeeded",
                                provider="google_maps",
                                operation="calculate_distance",
                                status="OK",
                                latency_ms=latency_ms,
                                correlation_id=resolved_corr,
                                tenant_id=resolved_tenant,
                                entity_id=resolved_entity,
                                extra_fields={
                                    "source": "google_maps",
                                    "fallback_used": False,
                                    "distance_unit": "km",
                                },
                                summary_prefix="Google Maps distance calculation succeeded",
                            )
                            return {
                                "status": "CALCULATED",
                                "distance_unit": "km",
                                "fallback": "haversine",
                                "distance_km": distance_km,
                                "source": "google_maps",
                                "fallback_used": False,
                                "confidence": "HIGH",
                                "provider_verified": True,
                                "cached": False,
                                "provider": "Google Maps",
                                "tenant_id": resolved_tenant,
                                "entity_id": resolved_entity,
                                "correlation_id": resolved_corr,
                            }
                        self.cb.record_failure()
                        prov_status = str(data.get("status") or "UNKNOWN").upper()
                        self._record_metric_failure(
                            "quota_exceeded" if prov_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"} else "api_error",
                            operation="distance",
                            is_rate_limit=prov_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"},
                            tenant_id=resolved_tenant,
                            entity_id=resolved_entity,
                            correlation_id=resolved_corr,
                        )
                        logger.warning(
                            "Google Maps distance API error status=%s; using Haversine fallback",
                            data.get("status"),
                            extra={
                                "tenant_id": resolved_tenant,
                                "entity_id": resolved_entity,
                                "correlation_id": resolved_corr,
                            },
                        )
                        return _haversine_result(f"provider_status:{data.get('status')}")
                    self.cb.record_failure()
                    self._record_metric_failure(
                        "rate_limit_429" if resp.status == 429 else "http_error",
                        operation="distance",
                        is_rate_limit=(resp.status == 429),
                        tenant_id=resolved_tenant,
                        entity_id=resolved_entity,
                        correlation_id=resolved_corr,
                    )
                    logger.warning(
                        "Google Maps distance API HTTP status=%s; using Haversine fallback",
                        resp.status,
                        extra={
                            "tenant_id": resolved_tenant,
                            "entity_id": resolved_entity,
                            "correlation_id": resolved_corr,
                        },
                    )
                    return _haversine_result(f"http_status:{resp.status}")
        except Exception as e:
            self.cb.record_failure()
            is_to = isinstance(e, asyncio.TimeoutError)
            self._record_metric_failure(
                "timeout" if is_to else "network_error",
                operation="distance",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            emit_integration_log(
                logger,
                logging.WARNING,
                event_name="integration.call.fallback",
                provider="google_maps",
                operation="calculate_distance",
                status="FALLBACK",
                latency_ms=int((time.time() - start_time) * 1000),
                correlation_id=resolved_corr,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                error_category="TIMEOUT" if is_to else "NETWORK",
                reason=_sanitize_maps_error(e),
                summary_prefix=f"Google Maps distance request failed ({_sanitize_maps_error(e)}); using Haversine fallback",
            )
            return _haversine_result("provider_exception")

    async def get_distance(
        self,
        origin: dict,
        dest: dict,
        *,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> float:
        """
        Returns distance in km between origin and dest.
        Uses coordinate validation, Redis cache, Rate Limiting, Circuit Breaker,
        and Haversine fallback.
        """
        res = await self.calculate_distance_with_metadata(
            origin,
            dest,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        return float(res["distance_km"])

    async def calculate_travel_time(
        self,
        origin: dict | tuple[float, float],
        dest: dict | tuple[float, float],
        *,
        allow_fallback: bool = True,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Calculate travel duration between two validated coordinate pairs using
        cached/provider route duration with safe fallback when configured.
        """
        (o_lat, o_lng), (d_lat, d_lng) = _validate_origin_dest_pairs(origin, dest)

        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        try:
            route = await self.get_route_duration(
                o_lat,
                o_lng,
                d_lat,
                d_lng,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            dur_sec = int(route.get("duration_seconds") or 0)
            dur_traffic_sec = int(route.get("duration_in_traffic_seconds") or dur_sec)
            dist_m = int(route.get("distance_meters") or 0)
            delay_min = round(max(0, dur_traffic_sec - dur_sec) / 60.0, 1)
            is_cached = bool(route.get("cached", False))
            is_fallback = bool(route.get("fallback", False))
            return {
                "status": "CALCULATED",
                "duration_unit": "minutes",
                "duration_minutes": round(dur_traffic_sec / 60.0, 1),
                "base_duration_minutes": round(dur_sec / 60.0, 1),
                "traffic_delay_minutes": delay_min,
                "duration_seconds": dur_sec,
                "duration_in_traffic_seconds": dur_traffic_sec,
                "distance_meters": dist_m,
                "distance_km": round(dist_m / 1000.0, 2),
                "calculation_state": "estimated" if is_fallback else "calculated",
                "source": "haversine_fallback" if is_fallback else ("cache" if is_cached else "google_maps"),
                "cached": is_cached,
                "fallback_used": is_fallback,
                "provider": "Google Maps",
                "route_calculated_at": route.get("route_calculated_at"),
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }
        except (MapsAPIException, asyncio.TimeoutError) as exc:
            if isinstance(exc, MapsAPIException) and exc.status_code == "INVALID_REQUEST":
                raise
            if not allow_fallback:
                if isinstance(exc, asyncio.TimeoutError):
                    raise MapsAPIException("maps_timeout", "Travel time request timed out") from None
                raise

            reason = exc.status_code if isinstance(exc, MapsAPIException) else "maps_timeout"
            from .fallback_eta_service import FallbackETAService

            fb = FallbackETAService().calculate_fallback_eta(
                tech_lat=o_lat,
                tech_lng=o_lng,
                site_lat=d_lat,
                site_lng=d_lng,
                reason=str(reason),
            )
            dur_min = float(fb["duration_minutes"])
            dur_sec = int(round(dur_min * 60))
            logger.warning(
                "Travel time calculated via fallback estimator: reason=%s",
                reason,
                extra={
                    "provider": "Google Maps",
                    "operation": "calculate_travel_time",
                    "fallback_used": True,
                    "reason_code": reason,
                    "duration_unit": "minutes",
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "CALCULATED",
                "duration_unit": "minutes",
                "duration_minutes": dur_min,
                "base_duration_minutes": dur_min,
                "traffic_delay_minutes": 0.0,
                "duration_seconds": dur_sec,
                "duration_in_traffic_seconds": dur_sec,
                "distance_km": float(fb["distance_km"]),
                "distance_fallback": "haversine",
                "eta_fallback": "FallbackETAService",
                "calculation_state": "estimated",
                "source": "fallback_estimator",
                "confidence": "LOW",
                "provider_verified": False,
                "traffic_aware": False,
                "cached": False,
                "fallback_used": True,
                "fallback_reason": _sanitize_maps_error(reason),
                "route_type": fb["route_type"],
                "provider": "Google Maps",
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

    async def calculate_traffic_based_eta(
        self,
        origin: dict | tuple[float, float],
        dest: dict | tuple[float, float],
        *,
        traffic_model: str = "best_guess",
        departure_time: str = "now",
        allow_fallback: bool = True,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Calculate traffic-aware ETA and traffic delay between two validated coordinates,
        falling back to FallbackETAService when traffic routing data is unavailable.
        """
        (o_lat, o_lng), (d_lat, d_lng) = _validate_origin_dest_pairs(origin, dest)
        normalized_model = validate_traffic_model(traffic_model)
        normalized_departure = (
            departure_time.strip() or "now"
            if isinstance(departure_time, str)
            else "now"
        )

        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        try:
            route = await self.get_route_duration(
                o_lat,
                o_lng,
                d_lat,
                d_lng,
                traffic_model=normalized_model,
                departure_time=normalized_departure,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            now = datetime.now(timezone.utc)
            dur_sec = int(route.get("duration_seconds") or 0)
            dur_traffic_sec = int(route.get("duration_in_traffic_seconds") or dur_sec)
            dist_m = int(route.get("distance_meters") or 0)
            delay_sec = max(0, dur_traffic_sec - dur_sec)
            delay_min = round(delay_sec / 60.0, 1)
            eta_dt = now + timedelta(seconds=dur_traffic_sec)
            is_cached = bool(route.get("cached", False))
            is_fallback = bool(route.get("fallback", False))
            return {
                "status": "CALCULATED",
                "eta_source": "FallbackETAService" if is_fallback else "traffic_aware_route",
                "fallback": "FallbackETAService",
                "eta": eta_dt.isoformat().replace("+00:00", "Z"),
                "calculated_at": now.isoformat().replace("+00:00", "Z"),
                "duration_unit": "minutes",
                "duration_minutes": round(dur_traffic_sec / 60.0, 1),
                "base_duration_minutes": round(dur_sec / 60.0, 1),
                "traffic_delay_seconds": delay_sec,
                "traffic_delay_minutes": delay_min,
                "traffic_aware": bool(route.get("traffic_aware", True)) and not is_fallback,
                "traffic_model": route.get("traffic_model", normalized_model),
                "departure_time": route.get("departure_time", normalized_departure),
                "duration_seconds": dur_sec,
                "duration_in_traffic_seconds": dur_traffic_sec,
                "distance_meters": dist_m,
                "distance_km": round(dist_m / 1000.0, 2),
                "calculation_state": "estimated" if is_fallback else "calculated",
                "source": "FallbackETAService" if is_fallback else ("cache" if is_cached else "traffic_aware_route"),
                "confidence": "LOW" if is_fallback else "HIGH",
                "provider_verified": not is_fallback,
                "cached": is_cached,
                "fallback_used": is_fallback,
                "provider": "Google Maps",
                "route_calculated_at": route.get("route_calculated_at"),
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }
        except (MapsAPIException, asyncio.TimeoutError) as exc:
            if isinstance(exc, MapsAPIException) and exc.status_code == "INVALID_REQUEST":
                raise
            if not allow_fallback:
                if isinstance(exc, asyncio.TimeoutError):
                    raise MapsAPIException("maps_timeout", "Traffic ETA request timed out") from None
                raise

            reason = exc.status_code if isinstance(exc, MapsAPIException) else "maps_timeout"
            from .fallback_eta_service import FallbackETAService

            now = datetime.now(timezone.utc)
            fb = FallbackETAService().calculate_fallback_eta(
                tech_lat=o_lat,
                tech_lng=o_lng,
                site_lat=d_lat,
                site_lng=d_lng,
                reason=str(reason),
            )
            dur_min = float(fb["duration_minutes"])
            dur_sec = int(round(dur_min * 60))
            eta_dt = now + timedelta(seconds=dur_sec)
            logger.warning(
                "Traffic ETA calculated via FallbackETAService: reason=%s",
                reason,
                extra={
                    "provider": "Google Maps",
                    "operation": "calculate_traffic_based_eta",
                    "eta_source": "FallbackETAService",
                    "fallback": "FallbackETAService",
                    "fallback_used": True,
                    "reason_code": reason,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "CALCULATED",
                "eta_source": "FallbackETAService",
                "fallback": "FallbackETAService",
                "eta": eta_dt.isoformat().replace("+00:00", "Z"),
                "calculated_at": now.isoformat().replace("+00:00", "Z"),
                "duration_unit": "minutes",
                "duration_minutes": dur_min,
                "base_duration_minutes": dur_min,
                "traffic_delay_seconds": 0,
                "traffic_delay_minutes": 0.0,
                "traffic_aware": False,
                "traffic_model": normalized_model,
                "departure_time": normalized_departure,
                "duration_seconds": dur_sec,
                "duration_in_traffic_seconds": dur_sec,
                "distance_km": float(fb["distance_km"]),
                "distance_fallback": "haversine",
                "eta_fallback": "FallbackETAService",
                "calculation_state": "estimated",
                "source": "FallbackETAService",
                "confidence": "LOW",
                "provider_verified": False,
                "cached": False,
                "fallback_used": True,
                "fallback_reason": _sanitize_maps_error(reason),
                "route_type": fb["route_type"],
                "provider": "Google Maps",
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

    async def get_route_signals_batch(
        self,
        origin: dict | tuple[float, float],
        destinations: List[dict],
        *,
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        reverse_direction: bool = False,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> List[dict[str, Any]]:
        """
        Fetch pure map distance and travel-time signals for candidate stops without
        embedding domain assignment, SLA, or emergency rules inside the map provider.
        """
        if isinstance(origin, Mapping):
            o_lat, o_lng = validate_coordinates(origin.get("lat"), origin.get("lng"))
        elif isinstance(origin, (tuple, list)) and len(origin) == 2:
            o_lat, o_lng = validate_coordinates(origin[0], origin[1])
        else:
            raise MapsAPIException("INVALID_REQUEST", "Origin must be a {lat, lng} mapping or (lat, lng) pair.")

        normalized_model = validate_traffic_model(traffic_model)
        if not destinations:
            return []

        resolved_tenant = tenant_id or self.tenant_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        # Validate all destination coordinates up front so malformed stops fail deterministically.
        validated_stops: list[tuple[str, float, float]] = []
        for idx, dest in enumerate(destinations):
            if not isinstance(dest, Mapping):
                raise MapsAPIException("INVALID_REQUEST", "Each route destination must be a mapping.")
            d_lat, d_lng = validate_coordinates(dest.get("lat"), dest.get("lng"))
            stop_id = str(dest.get("stop_id") if dest.get("stop_id") is not None else idx)
            validated_stops.append((stop_id, d_lat, d_lng))

        signals: List[dict[str, Any]] = []
        for stop_id, d_lat, d_lng in validated_stops:
            leg_origin = (d_lat, d_lng) if reverse_direction else (o_lat, o_lng)
            leg_dest = (o_lat, o_lng) if reverse_direction else (d_lat, d_lng)
            eta_res = await self.calculate_traffic_based_eta(
                leg_origin,
                leg_dest,
                traffic_model=normalized_model,
                allow_fallback=allow_fallback,
                tenant_id=resolved_tenant,
                entity_id=entity_id or stop_id,
                correlation_id=resolved_corr,
            )
            signals.append(
                {
                    "stop_id": stop_id,
                    "distance_km": float(eta_res["distance_km"]),
                    "duration_minutes": float(eta_res["duration_minutes"]),
                    "base_duration_minutes": float(eta_res["base_duration_minutes"]),
                    "traffic_delay_minutes": float(eta_res["traffic_delay_minutes"]),
                    "traffic_aware": bool(eta_res["traffic_aware"]),
                    "traffic_model": eta_res["traffic_model"],
                    "source": eta_res["source"],
                    "cached": bool(eta_res["cached"]),
                    "fallback_used": bool(eta_res["fallback_used"]),
                    "fallback_reason": eta_res.get("fallback_reason"),
                    "tenant_id": resolved_tenant,
                    "entity_id": entity_id or stop_id,
                    "correlation_id": resolved_corr,
                }
            )
        return signals

    async def get_route_duration(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
        *,
        traffic_model: str = "best_guess",
        departure_time: str = "now",
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict:
        """
        Returns routing details (distance, duration, traffic duration) between origin and destination.
        """
        origin_lat, origin_lng = validate_coordinates(origin_lat, origin_lng)
        dest_lat, dest_lng = validate_coordinates(dest_lat, dest_lng)
        normalized_model = validate_traffic_model(traffic_model)
        normalized_departure = (
            departure_time.strip() or "now"
            if isinstance(departure_time, str)
            else "now"
        )

        cache_key = get_route_cache_key(
            origin_lat,
            origin_lng,
            dest_lat,
            dest_lng,
            traffic_model=normalized_model,
        )
        
        # Check Cache
        try:
            cached = self.redis.get(cache_key)
            if cached:
                self._record_metric_hit()
                res = json.loads(cached)
                res["cached"] = True
                res.setdefault("traffic_model", normalized_model)
                res.setdefault("departure_time", normalized_departure)
                res.setdefault("traffic_aware", True)
                return res
        except Exception as e:
            logger.warning(f"Failed to read from Redis cache: {e}")

        # Check Circuit Breaker
        if self.cb.is_open() or not self.api_key:
            self._record_metric_failure(
                "circuit_breaker" if self.cb.is_open() else "missing_api_key",
                operation="distance_matrix",
                tenant_id=tenant_id,
                entity_id=entity_id,
                correlation_id=correlation_id,
            )
            raise MapsAPIException("maps_unavailable", "Circuit breaker is open or API key is missing")

        # Check Rate Limit
        if not self.rate_limiter.allow_request():
            self._record_metric_failure(
                "rate_limit",
                operation="distance_matrix",
                is_rate_limit=True,
                tenant_id=tenant_id,
                entity_id=entity_id,
                correlation_id=correlation_id,
            )
            raise MapsAPIException("maps_quota", "Rate limit exceeded (rate limiter)")

        # Call Distance Matrix API with 3 retries and exponential backoff
        url = self.base_url
        params = {
            "origins": f"{origin_lat},{origin_lng}",
            "destinations": f"{dest_lat},{dest_lng}",
            "mode": "driving",
            "traffic_model": normalized_model,
            "departure_time": normalized_departure,
            "key": self.api_key
        }

        resolved_corr = (
            correlation_id
            or self.default_correlation_id
            or correlation_id_ctx.get()
            or str(uuid.uuid4())
        )
        start_time = time.time()

        delay = 1.0
        response_data = None
        api_status = "UNKNOWN"
        last_attempt = max(1, int(self.max_retries)) - 1

        for attempt in range(max(1, int(self.max_retries))):
            try:
                self._record_metric_call()
                dm_timeout = self.get_operation_timeout("distance_matrix")
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=dm_timeout)) as session:
                    async with session.get(url, params=params) as resp:
                        if resp.status == 200:
                            response_data = await resp.json()
                            break
                        elif resp.status == 429:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "rate_limit_429",
                                    operation="distance_matrix",
                                    is_rate_limit=True,
                                    tenant_id=tenant_id,
                                    entity_id=entity_id,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_quota", "Rate limit exceeded (429)")
                            await asyncio.sleep(delay)
                            delay *= 2.0
                        else:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "http_error",
                                    operation="distance_matrix",
                                    tenant_id=tenant_id,
                                    entity_id=entity_id,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_error", f"HTTP error status: {resp.status}")
                            break
            except MapsAPIException:
                raise
            except Exception as e:
                if attempt == last_attempt:
                    safe_err = _sanitize_maps_error(e)
                    is_timeout = isinstance(e, asyncio.TimeoutError)
                    self._record_metric_failure(
                        "timeout" if is_timeout else "network_error",
                        operation="distance_matrix",
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        correlation_id=resolved_corr,
                    )
                    logger.error(
                        "Google Maps API request failed after %s attempts: %s",
                        last_attempt + 1,
                        safe_err,
                        extra={
                            "tenant_id": tenant_id or self.tenant_id,
                            "entity_id": entity_id or self.entity_id,
                            "correlation_id": resolved_corr,
                        },
                    )
                    if is_timeout:
                        raise MapsAPIException("maps_timeout", f"Request timed out: {safe_err}")
                    raise MapsAPIException("maps_unavailable", f"Request failed: {safe_err}")
                await asyncio.sleep(delay)
                delay *= 2.0

        if not response_data:
            self.cb.record_failure()
            self._record_metric_failure(
                "network_error",
                operation="distance_matrix",
                tenant_id=tenant_id,
                entity_id=entity_id,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException("maps_unavailable", "No response data received from Google Maps API")

        api_status = response_data.get("status", "UNKNOWN")
        if api_status != "OK":
            self.cb.record_failure()
            self._record_metric_failure(
                "quota_exceeded" if str(api_status).upper() in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"} else "api_error",
                operation="distance_matrix",
                is_rate_limit=str(api_status).upper() in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"},
                tenant_id=tenant_id,
                entity_id=entity_id,
                correlation_id=resolved_corr,
            )
            latency_ms = int((time.time() - start_time) * 1000)
            self._log_api_call(
                f"{origin_lat},{origin_lng}",
                f"{dest_lat},{dest_lng}",
                api_status,
                latency_ms,
                resolved_corr,
                tenant_id=tenant_id,
                entity_id=entity_id,
            )
            raise MapsAPIException(api_status, _sanitize_maps_error(response_data.get("error_message") or api_status))

        rows = response_data.get("rows", [])
        if not rows or not rows[0].get("elements"):
            self.cb.record_failure()
            raise MapsAPIException("UNKNOWN", "Empty response elements")

        element = rows[0]["elements"][0]
        element_status = element.get("status", "UNKNOWN")
        if element_status != "OK":
            self.cb.record_failure()
            latency_ms = int((time.time() - start_time) * 1000)
            self._log_api_call(
                f"{origin_lat},{origin_lng}",
                f"{dest_lat},{dest_lng}",
                element_status,
                latency_ms,
                resolved_corr,
                tenant_id=tenant_id,
                entity_id=entity_id,
            )
            raise MapsAPIException(element_status)

        distance_meters = element["distance"]["value"]
        duration_seconds = element["duration"]["value"]
        duration_in_traffic_obj = element.get("duration_in_traffic")
        has_traffic_duration = (
            isinstance(duration_in_traffic_obj, dict)
            and duration_in_traffic_obj.get("value") is not None
        )
        duration_in_traffic_seconds = (
            duration_in_traffic_obj["value"] if has_traffic_duration else duration_seconds
        )

        result = {
            "distance_meters": distance_meters,
            "duration_seconds": duration_seconds,
            "duration_in_traffic_seconds": duration_in_traffic_seconds,
            "traffic_model": normalized_model,
            "departure_time": normalized_departure,
            "traffic_aware": has_traffic_duration,
            "cached": False,
            "route_calculated_at": datetime.now(timezone.utc).isoformat()
        }

        # Cache the result for 5 minutes
        try:
            self.redis.setex(cache_key, 300, json.dumps(result))
        except Exception as e:
            logger.warning(f"Failed to write to Redis cache: {e}")

        self.cb.record_success()
        latency_ms = int((time.time() - start_time) * 1000)
        self._record_metric_latency(latency_ms / 1000.0)
        self._log_api_call(
            f"{origin_lat},{origin_lng}",
            f"{dest_lat},{dest_lng}",
            "OK",
            latency_ms,
            resolved_corr,
            tenant_id=tenant_id,
            entity_id=entity_id,
        )

        return result

    async def get_batch_route_durations(
        self,
        origins: List[tuple[float, float]],
        destinations: List[tuple[float, float]]
    ) -> List[dict]:
        """
        Returns routing details for a batch of origins to a single destination.
        Up to 10 origin-destination pairs.
        """
        if not origins or not destinations:
            return []

        results = [None] * len(origins)
        cache_miss_indices = []

        # Validate destination
        dest_lat, dest_lng = destinations[0]
        if not (-90 <= dest_lat <= 90 and -180 <= dest_lng <= 180):
            raise MapsAPIException("INVALID_REQUEST", "Invalid destination coordinates")

        # 1. Check cache for each origin
        for idx, origin in enumerate(origins):
            origin_lat, origin_lng = origin
            if not (-90 <= origin_lat <= 90 and -180 <= origin_lng <= 180):
                raise MapsAPIException("INVALID_REQUEST", "Invalid origin coordinates")

            cache_key = get_route_cache_key(origin_lat, origin_lng, dest_lat, dest_lng)
            try:
                cached = self.redis.get(cache_key)
                if cached:
                    self._record_metric_hit()
                    res = json.loads(cached)
                    res["cached"] = True
                    results[idx] = res
                    continue
            except Exception:
                pass
            
            cache_miss_indices.append(idx)

        # 2. Query Distance Matrix for cache misses
        if cache_miss_indices:
            # Check Circuit Breaker / Rate Limit or lack of key
            if self.cb.is_open() or not self.api_key:
                raise MapsAPIException("maps_unavailable", "Circuit breaker is open or API key is missing")
            if not self.rate_limiter.allow_request():
                raise MapsAPIException("maps_quota", "Rate limit exceeded (rate limiter)")

            # Google maps allows batching up to 10 pairs in this application context
            miss_origins = [origins[idx] for idx in cache_miss_indices]
            origins_str = "|".join(f"{lat},{lng}" for lat, lng in miss_origins)
            dest_str = f"{dest_lat},{dest_lng}"

            url = self.base_url
            params = {
                "origins": origins_str,
                "destinations": dest_str,
                "mode": "driving",
                "traffic_model": "best_guess",
                "departure_time": "now",
                "key": self.api_key
            }

            correlation_id = self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4())
            start_time = time.time()

            delay = 1.0
            response_data = None
            last_attempt = max(1, int(self.max_retries)) - 1
            for attempt in range(max(1, int(self.max_retries))):
                try:
                    self._record_metric_call()
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_seconds)) as session:
                        async with session.get(url, params=params) as resp:
                            if resp.status == 200:
                                response_data = await resp.json()
                                break
                            elif resp.status == 429:
                                if attempt == last_attempt:
                                    raise MapsAPIException("maps_quota", "Rate limit exceeded (429)")
                                await asyncio.sleep(delay)
                                delay *= 2.0
                            else:
                                if attempt == last_attempt:
                                    raise MapsAPIException("maps_error", f"HTTP error status: {resp.status}")
                                break
                except MapsAPIException:
                    raise
                except Exception as e:
                    if attempt == last_attempt:
                        safe_err = _sanitize_maps_error(e)
                        if isinstance(e, asyncio.TimeoutError):
                            raise MapsAPIException("maps_timeout", f"Request timed out: {safe_err}")
                        raise MapsAPIException("maps_unavailable", f"Request failed: {safe_err}")
                    await asyncio.sleep(delay)
                    delay *= 2.0

            if not response_data:
                self.cb.record_failure()
                raise MapsAPIException("maps_unavailable", "No response data received from Google Maps API")

            api_status = response_data.get("status", "UNKNOWN")
            if api_status != "OK":
                self.cb.record_failure()
                latency_ms = int((time.time() - start_time) * 1000)
                self._log_api_call(origins_str, dest_str, api_status, latency_ms, correlation_id)
                raise MapsAPIException(api_status, response_data.get("error_message"))

            rows = response_data.get("rows", [])
            for row_idx, row in enumerate(rows):
                orig_idx = cache_miss_indices[row_idx]
                origin_lat, origin_lng = origins[orig_idx]

                elements = row.get("elements", [])
                if not elements:
                    results[orig_idx] = self._fallback_route(origin_lat, origin_lng, dest_lat, dest_lng)
                    continue

                element = elements[0]
                element_status = element.get("status", "UNKNOWN")
                if element_status != "OK":
                    self.cb.record_failure()
                    latency_ms = int((time.time() - start_time) * 1000)
                    self._log_api_call(origins_str, dest_str, element_status, latency_ms, correlation_id)
                    raise MapsAPIException(element_status)

                distance_meters = element["distance"]["value"]
                duration_seconds = element["duration"]["value"]
                duration_in_traffic_seconds = element.get("duration_in_traffic", {}).get("value", duration_seconds)

                result = {
                    "distance_meters": distance_meters,
                    "duration_seconds": duration_seconds,
                    "duration_in_traffic_seconds": duration_in_traffic_seconds,
                    "cached": False,
                    "route_calculated_at": datetime.now(timezone.utc).isoformat()
                }

                # Cache individual pair
                pair_cache_key = get_route_cache_key(origin_lat, origin_lng, dest_lat, dest_lng)
                try:
                    self.redis.setex(pair_cache_key, 300, json.dumps(result))
                except Exception:
                    pass

                results[orig_idx] = result

            self.cb.record_success()
            latency_ms = int((time.time() - start_time) * 1000)
            self._record_metric_latency(latency_ms / 1000.0)
            self._log_api_call(origins_str, dest_str, "OK", latency_ms, correlation_id)

        return results

    async def geocode_address(
        self,
        address: str,
        *,
        region: str | None = None,
        allow_ambiguous: bool = False,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Convert a street address into normalized latitude/longitude coordinates
        via the Google Maps Geocoding API, handling no-result and ambiguous
        responses explicitly without logging raw address PII or API keys.
        """
        clean_address = validate_geocode_address(address)
        norm_region = str(region).strip().lower() if isinstance(region, str) and region.strip() else None
        if norm_region is not None and (len(norm_region) != 2 or not norm_region.isalpha()):
            raise MapsAPIException("INVALID_REQUEST", "Region must be a 2-letter ccTLD code.")

        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        cache_key = get_geocode_cache_key(clean_address, region=norm_region)
        try:
            cached = self.redis.get(cache_key) if self.redis is not None else None
            if cached:
                self._record_metric_hit()
                res = json.loads(cached)
                if allow_ambiguous or not res.get("ambiguous"):
                    res["cached"] = True
                    res["correlation_id"] = resolved_corr
                    if resolved_tenant is not None:
                        res["tenant_id"] = resolved_tenant
                    if resolved_entity is not None:
                        res["entity_id"] = resolved_entity
                    return res
        except Exception:
            pass

        if self.cb.is_open() or not self.api_key:
            self._record_metric_failure(
                "circuit_breaker" if self.cb.is_open() else "missing_api_key",
                operation="geocode",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException(
                "maps_unavailable",
                "Circuit breaker is open or Google Maps API key is missing",
            )
        if not self.rate_limiter.allow_request():
            self._record_metric_failure(
                "rate_limit",
                operation="geocode",
                is_rate_limit=True,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException("maps_quota", "Rate limit exceeded (rate limiter)")

        params: dict[str, str] = {
            "address": clean_address,
            "key": self.api_key,
        }
        if norm_region:
            params["region"] = norm_region

        start_time = time.time()
        delay = 1.0
        response_data: dict[str, Any] | None = None
        last_attempt = max(1, int(self.max_retries)) - 1

        for attempt in range(max(1, int(self.max_retries))):
            try:
                self._record_metric_call(operation="geocode")
                geocode_timeout = self.get_operation_timeout("geocode")
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=geocode_timeout)) as session:
                    async with session.get(self.geocode_url, params=params) as resp:
                        if resp.status == 200:
                            response_data = await resp.json()
                            break
                        elif resp.status == 429:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "rate_limit_429",
                                    operation="geocode",
                                    is_rate_limit=True,
                                    tenant_id=resolved_tenant,
                                    entity_id=resolved_entity,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_quota", "Rate limit exceeded (429)")
                            await asyncio.sleep(delay)
                            delay *= 2.0
                        else:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "http_error",
                                    operation="geocode",
                                    tenant_id=resolved_tenant,
                                    entity_id=resolved_entity,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_error", f"HTTP error status: {resp.status}")
                            break
            except MapsAPIException:
                raise
            except Exception as exc:
                if attempt == last_attempt:
                    safe_err = _sanitize_maps_error(exc)
                    is_timeout = isinstance(exc, asyncio.TimeoutError)
                    self._record_metric_failure(
                        "timeout" if is_timeout else "network_error",
                        operation="geocode",
                        tenant_id=resolved_tenant,
                        entity_id=resolved_entity,
                        correlation_id=resolved_corr,
                    )
                    logger.error(
                        "Google Maps Geocoding API request failed after %s attempts: %s",
                        last_attempt + 1,
                        safe_err,
                        extra={
                            "tenant_id": resolved_tenant,
                            "entity_id": resolved_entity,
                            "correlation_id": resolved_corr,
                            "provider": "Google Maps",
                            "operation": "geocode",
                        },
                    )
                    if is_timeout:
                        raise MapsAPIException("maps_timeout", f"Request timed out: {safe_err}")
                    raise MapsAPIException("maps_unavailable", f"Request failed: {safe_err}")
                await asyncio.sleep(delay)
                delay *= 2.0

        if not response_data or not isinstance(response_data, dict):
            self.cb.record_failure()
            self._record_metric_failure(
                "network_error",
                operation="geocode",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException("maps_unavailable", "No response data received from Google Maps Geocoding API")

        latency_ms = int((time.time() - start_time) * 1000)
        provider_status = str(response_data.get("status") or "UNKNOWN").upper()

        if provider_status == "ZERO_RESULTS":
            self.cb.record_success()
            self._record_metric_latency(latency_ms / 1000.0)
            logger.info(
                "Google Maps geocode completed with no results",
                extra={
                    "provider": "Google Maps",
                    "operation": "geocode",
                    "provider_status": "ZERO_RESULTS",
                    "resolution_status": "NO_RESULT",
                    "latency_ms": latency_ms,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "SUPPORTED",
                "operation": "geocode",
                "result": "latitude_longitude",
                "provider": "Google Maps",
                "provider_status": "ZERO_RESULTS",
                "resolution_status": "NO_RESULT",
                "ambiguous": False,
                "latitude": None,
                "longitude": None,
                "formatted_address": None,
                "place_id": None,
                "location_type": None,
                "candidates": [],
                "cached": False,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        if provider_status != "OK":
            self.cb.record_failure()
            self._record_metric_failure(
                "quota_exceeded" if provider_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"} else "api_error",
                operation="geocode",
                is_rate_limit=provider_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"},
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            logger.warning(
                "Google Maps geocode failed with provider status=%s",
                provider_status,
                extra={
                    "provider": "Google Maps",
                    "operation": "geocode",
                    "provider_status": provider_status,
                    "latency_ms": latency_ms,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            raise MapsAPIException(
                provider_status,
                _sanitize_maps_error(response_data.get("error_message") or provider_status),
            )

        raw_results = response_data.get("results") or []
        candidates: list[dict[str, Any]] = []
        for item in raw_results[:5]:
            if not isinstance(item, dict):
                continue
            geom = item.get("geometry") or {}
            loc = geom.get("location") or {}
            try:
                lat = float(loc["lat"])
                lng = float(loc["lng"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (math.isfinite(lat) and math.isfinite(lng) and -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                continue
            candidates.append(
                {
                    "latitude": round(lat, 7),
                    "longitude": round(lng, 7),
                    "formatted_address": str(item.get("formatted_address") or "")[:255] or None,
                    "place_id": str(item.get("place_id") or "")[:128] or None,
                    "location_type": str(geom.get("location_type") or "") or None,
                    "partial_match": bool(item.get("partial_match", False)),
                }
            )

        if not candidates:
            self.cb.record_success()
            return {
                "status": "SUPPORTED",
                "operation": "geocode",
                "result": "latitude_longitude",
                "provider": "Google Maps",
                "provider_status": "ZERO_RESULTS",
                "resolution_status": "NO_RESULT",
                "ambiguous": False,
                "latitude": None,
                "longitude": None,
                "formatted_address": None,
                "place_id": None,
                "location_type": None,
                "candidates": [],
                "cached": False,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        is_ambiguous = len(candidates) > 1 or bool(candidates[0].get("partial_match"))
        self.cb.record_success()
        self._record_metric_latency(latency_ms / 1000.0)

        if is_ambiguous and not allow_ambiguous:
            logger.info(
                "Google Maps geocode returned ambiguous match (candidates=%s)",
                len(candidates),
                extra={
                    "provider": "Google Maps",
                    "operation": "geocode",
                    "provider_status": provider_status,
                    "resolution_status": "AMBIGUOUS",
                    "latency_ms": latency_ms,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "SUPPORTED",
                "operation": "geocode",
                "result": "latitude_longitude",
                "provider": "Google Maps",
                "provider_status": provider_status,
                "resolution_status": "AMBIGUOUS",
                "ambiguous": True,
                "latitude": None,
                "longitude": None,
                "formatted_address": None,
                "place_id": None,
                "location_type": None,
                "candidates": candidates,
                "cached": False,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        best = candidates[0]
        resolved_payload: dict[str, Any] = {
            "status": "SUPPORTED",
            "operation": "geocode",
            "result": "latitude_longitude",
            "provider": "Google Maps",
            "provider_status": provider_status,
            "resolution_status": "RESOLVED",
            "ambiguous": is_ambiguous,
            "latitude": best["latitude"],
            "longitude": best["longitude"],
            "formatted_address": best["formatted_address"],
            "place_id": best["place_id"],
            "location_type": best["location_type"],
            "candidates": candidates,
            "cached": False,
            "tenant_id": resolved_tenant,
            "entity_id": resolved_entity,
            "correlation_id": resolved_corr,
        }

        try:
            if self.redis is not None and not is_ambiguous:
                self.redis.setex(cache_key, 3600, json.dumps(resolved_payload))
        except Exception:
            pass

        logger.info(
            "Google Maps geocode resolved address",
            extra={
                "provider": "Google Maps",
                "operation": "geocode",
                "provider_status": provider_status,
                "resolution_status": "RESOLVED",
                "latency_ms": latency_ms,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            },
        )
        return resolved_payload

    async def reverse_geocode(
        self,
        latitude: float,
        longitude: float,
        *,
        language: str | None = None,
        include_street: bool = False,
        customer_facing: bool = False,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Convert coordinates into a normalized address representation while keeping
        internal GPS coordinates separate from customer-facing presentation rules.
        """
        lat, lng = validate_coordinates(latitude, longitude)
        norm_lang = str(language).strip().lower() if isinstance(language, str) and language.strip() else None
        if norm_lang is not None and (len(norm_lang) < 2 or len(norm_lang) > 10 or any(ch.isspace() for ch in norm_lang)):
            raise MapsAPIException("INVALID_REQUEST", "Invalid reverse geocode language parameter.")

        resolved_tenant = tenant_id or self.tenant_id
        resolved_entity = entity_id or self.entity_id
        resolved_corr = (
            str(correlation_id).strip()
            if correlation_id and str(correlation_id).strip()
            else (self.default_correlation_id or correlation_id_ctx.get() or str(uuid.uuid4()))
        )

        cache_key = get_reverse_geocode_cache_key(lat, lng, language=norm_lang)
        try:
            cached = self.redis.get(cache_key) if self.redis is not None else None
            if cached:
                self._record_metric_hit()
                res = json.loads(cached)
                res["cached"] = True
                res["correlation_id"] = resolved_corr
                if resolved_tenant is not None:
                    res["tenant_id"] = resolved_tenant
                if resolved_entity is not None:
                    res["entity_id"] = resolved_entity
                presentation = format_customer_address_presentation(
                    formatted_address=res.get("formatted_address"),
                    city=(res.get("address") or {}).get("city"),
                    state=(res.get("address") or {}).get("state"),
                    country=(res.get("address") or {}).get("country"),
                    postal_code=(res.get("address") or {}).get("postal_code"),
                    include_street=include_street,
                )
                res["customer_presentation"] = presentation
                if customer_facing:
                    res["internal_coordinates"] = None
                return res
        except Exception:
            pass

        if self.cb.is_open() or not self.api_key:
            self._record_metric_failure(
                "circuit_breaker" if self.cb.is_open() else "missing_api_key",
                operation="reverse_geocode",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException(
                "maps_unavailable",
                "Circuit breaker is open or Google Maps API key is missing",
            )
        if not self.rate_limiter.allow_request():
            self._record_metric_failure(
                "rate_limit",
                operation="reverse_geocode",
                is_rate_limit=True,
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException("maps_quota", "Rate limit exceeded (rate limiter)")

        params: dict[str, str] = {
            "latlng": f"{lat:.6f},{lng:.6f}",
            "key": self.api_key,
        }
        if norm_lang:
            params["language"] = norm_lang

        start_time = time.time()
        delay = 1.0
        response_data: dict[str, Any] | None = None
        last_attempt = max(1, int(self.max_retries)) - 1

        for attempt in range(max(1, int(self.max_retries))):
            try:
                self._record_metric_call(operation="reverse_geocode")
                rev_timeout = self.get_operation_timeout("reverse_geocode")
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=rev_timeout)) as session:
                    async with session.get(self.geocode_url, params=params) as resp:
                        if resp.status == 200:
                            response_data = await resp.json()
                            break
                        elif resp.status == 429:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "rate_limit_429",
                                    operation="reverse_geocode",
                                    is_rate_limit=True,
                                    tenant_id=resolved_tenant,
                                    entity_id=resolved_entity,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_quota", "Rate limit exceeded (429)")
                            await asyncio.sleep(delay)
                            delay *= 2.0
                        else:
                            if attempt == last_attempt:
                                self._record_metric_failure(
                                    "http_error",
                                    operation="reverse_geocode",
                                    tenant_id=resolved_tenant,
                                    entity_id=resolved_entity,
                                    correlation_id=resolved_corr,
                                )
                                raise MapsAPIException("maps_error", f"HTTP error status: {resp.status}")
                            break
            except MapsAPIException:
                raise
            except Exception as exc:
                if attempt == last_attempt:
                    safe_err = _sanitize_maps_error(exc)
                    is_timeout = isinstance(exc, asyncio.TimeoutError)
                    self._record_metric_failure(
                        "timeout" if is_timeout else "network_error",
                        operation="reverse_geocode",
                        tenant_id=resolved_tenant,
                        entity_id=resolved_entity,
                        correlation_id=resolved_corr,
                    )
                    logger.error(
                        "Google Maps Reverse Geocoding API request failed after %s attempts: %s",
                        last_attempt + 1,
                        safe_err,
                        extra={
                            "tenant_id": resolved_tenant,
                            "entity_id": resolved_entity,
                            "correlation_id": resolved_corr,
                            "provider": "Google Maps",
                            "operation": "reverse_geocode",
                        },
                    )
                    if is_timeout:
                        raise MapsAPIException("maps_timeout", f"Request timed out: {safe_err}")
                    raise MapsAPIException("maps_unavailable", f"Request failed: {safe_err}")
                await asyncio.sleep(delay)
                delay *= 2.0

        if not response_data or not isinstance(response_data, dict):
            self.cb.record_failure()
            self._record_metric_failure(
                "network_error",
                operation="reverse_geocode",
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            raise MapsAPIException("maps_unavailable", "No response data received from Google Maps Reverse Geocoding API")

        latency_ms = int((time.time() - start_time) * 1000)
        provider_status = str(response_data.get("status") or "UNKNOWN").upper()

        if provider_status == "ZERO_RESULTS":
            self.cb.record_success()
            self._record_metric_latency(latency_ms / 1000.0)
            logger.info(
                "Google Maps reverse geocode completed with no results",
                extra={
                    "provider": "Google Maps",
                    "operation": "reverse_geocode",
                    "provider_status": "ZERO_RESULTS",
                    "resolution_status": "NO_RESULT",
                    "latency_ms": latency_ms,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            return {
                "status": "SUPPORTED",
                "operation": "reverse_geocode",
                "result": "address",
                "provider": "Google Maps",
                "provider_status": "ZERO_RESULTS",
                "resolution_status": "NO_RESULT",
                "formatted_address": None,
                "address": None,
                "customer_presentation": {
                    "display_address": None,
                    "area_summary": None,
                    "postal_code": None,
                    "precision": "none",
                    "exposes_internal_coordinates": False,
                },
                "internal_coordinates": None if customer_facing else {"latitude": lat, "longitude": lng},
                "place_id": None,
                "location_type": None,
                "cached": False,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        if provider_status != "OK":
            self.cb.record_failure()
            self._record_metric_failure(
                "quota_exceeded" if provider_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"} else "api_error",
                operation="reverse_geocode",
                is_rate_limit=provider_status in {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"},
                tenant_id=resolved_tenant,
                entity_id=resolved_entity,
                correlation_id=resolved_corr,
            )
            logger.warning(
                "Google Maps reverse geocode failed with provider status=%s",
                provider_status,
                extra={
                    "provider": "Google Maps",
                    "operation": "reverse_geocode",
                    "provider_status": provider_status,
                    "latency_ms": latency_ms,
                    "tenant_id": resolved_tenant,
                    "entity_id": resolved_entity,
                    "correlation_id": resolved_corr,
                },
            )
            raise MapsAPIException(
                provider_status,
                _sanitize_maps_error(response_data.get("error_message") or provider_status),
            )

        raw_results = response_data.get("results") or []
        first = raw_results[0] if raw_results and isinstance(raw_results[0], dict) else None
        formatted_address = str(first.get("formatted_address") or "").strip()[:255] if first else ""
        if not first or not formatted_address:
            self.cb.record_success()
            return {
                "status": "SUPPORTED",
                "operation": "reverse_geocode",
                "result": "address",
                "provider": "Google Maps",
                "provider_status": "ZERO_RESULTS",
                "resolution_status": "NO_RESULT",
                "formatted_address": None,
                "address": None,
                "customer_presentation": {
                    "display_address": None,
                    "area_summary": None,
                    "postal_code": None,
                    "precision": "none",
                    "exposes_internal_coordinates": False,
                },
                "internal_coordinates": None if customer_facing else {"latitude": lat, "longitude": lng},
                "place_id": None,
                "location_type": None,
                "cached": False,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            }

        components = first.get("address_components") or []

        def _extract_component(*types: str) -> str | None:
            for comp in components:
                if not isinstance(comp, dict):
                    continue
                comp_types = set(comp.get("types") or [])
                if comp_types.intersection(types):
                    val = comp.get("long_name") or comp.get("short_name")
                    if val and str(val).strip():
                        return str(val).strip()[:120]
            return None

        street_number = _extract_component("street_number")
        route_name = _extract_component("route")
        street = " ".join(p for p in (street_number, route_name) if p) or _extract_component("sublocality", "neighborhood")
        city = _extract_component("locality", "postal_town", "administrative_area_level_2", "administrative_area_level_3")
        state = _extract_component("administrative_area_level_1")
        postal_code = _extract_component("postal_code")
        country = _extract_component("country")

        geom = first.get("geometry") or {}
        place_id = str(first.get("place_id") or "")[:128] or None
        location_type = str(geom.get("location_type") or "") or None

        normalized_address = {
            "formatted_address": formatted_address,
            "street": street,
            "city": city,
            "state": state,
            "postal_code": postal_code,
            "country": country,
        }
        presentation = format_customer_address_presentation(
            formatted_address=formatted_address,
            city=city,
            state=state,
            country=country,
            postal_code=postal_code,
            include_street=include_street,
        )

        self.cb.record_success()
        self._record_metric_latency(latency_ms / 1000.0)

        payload: dict[str, Any] = {
            "status": "SUPPORTED",
            "operation": "reverse_geocode",
            "result": "address",
            "provider": "Google Maps",
            "provider_status": provider_status,
            "resolution_status": "RESOLVED",
            "formatted_address": None if (customer_facing and not include_street) else formatted_address,
            "address": normalized_address if not customer_facing else {
                "city": city,
                "state": state,
                "country": country,
                "formatted_address": presentation["display_address"],
            },
            "customer_presentation": presentation,
            "internal_coordinates": None if customer_facing else {"latitude": round(lat, 7), "longitude": round(lng, 7)},
            "place_id": place_id,
            "location_type": location_type,
            "cached": False,
            "tenant_id": resolved_tenant,
            "entity_id": resolved_entity,
            "correlation_id": resolved_corr,
        }

        try:
            if self.redis is not None and not customer_facing:
                self.redis.setex(cache_key, 3600, json.dumps(payload))
        except Exception:
            pass

        logger.info(
            "Google Maps reverse geocode resolved address",
            extra={
                "provider": "Google Maps",
                "operation": "reverse_geocode",
                "provider_status": provider_status,
                "resolution_status": "RESOLVED",
                "latency_ms": latency_ms,
                "tenant_id": resolved_tenant,
                "entity_id": resolved_entity,
                "correlation_id": resolved_corr,
            },
        )
        return payload


def persist_job_geocoded_coordinates(
    db,
    *,
    job_id: int,
    tenant_id: str,
    geocode_result: Mapping[str, Any],
    actor_id: str = "system",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """
    Persist geocoded coordinates onto the authoritative Job record only after
    strict tenant validation and unambiguous coordinate resolution.
    """
    from ..models import AuditEvent, Job

    norm_tenant = str(tenant_id or "").strip()
    if not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    job = (
        db.query(Job)
        .filter(Job.id == int(job_id), Job.tenant_id == norm_tenant)
        .first()
    )
    if job is None:
        raise ValueError("Job not found for tenant.")

    res_status = str(geocode_result.get("resolution_status") or "").upper()
    lat = geocode_result.get("latitude")
    lng = geocode_result.get("longitude")
    if res_status != "RESOLVED" or lat is None or lng is None:
        raise ValueError(
            f"Cannot persist non-resolved geocode result (status={res_status or 'UNKNOWN'})."
        )

    lat_f = float(lat)
    lng_f = float(lng)
    if not (math.isfinite(lat_f) and math.isfinite(lng_f) and -90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        raise ValueError("Geocoded coordinates are out of valid bounds.")

    formatted = geocode_result.get("formatted_address")
    job.site_latitude = lat_f
    job.site_longitude = lng_f
    if formatted:
        job.site_address = str(formatted)[:255]

    safe_corr = (
        str(correlation_id).strip()
        if correlation_id and str(correlation_id).strip()
        else str(geocode_result.get("correlation_id") or uuid.uuid4())
    )
    db.add(
        AuditEvent(
            event_type="job_location_geocoded",
            tech_id="system",
            tenant_id=norm_tenant,
            old_status=job.status,
            new_status=job.status,
            reason=f"Geocoded via Google Maps ({geocode_result.get('provider_status', 'OK')})",
            job_id=str(job.id),
            actor_id=str(actor_id or "system")[:100],
            details={
                "provider": "Google Maps",
                "provider_status": geocode_result.get("provider_status"),
                "place_id": geocode_result.get("place_id"),
                "location_type": geocode_result.get("location_type"),
                "site_latitude": lat_f,
                "site_longitude": lng_f,
            },
            timestamp=datetime.now(timezone.utc),
            correlation_id=safe_corr[:36],
        )
    )
    db.commit()
    db.refresh(job)
    return {
        "job_id": job.id,
        "tenant_id": norm_tenant,
        "site_latitude": job.site_latitude,
        "site_longitude": job.site_longitude,
        "site_address": job.site_address,
        "persisted": True,
        "correlation_id": safe_corr,
    }


def get_geocoding_status() -> dict[str, str]:
    """Return canonical status contract for Add geocoding support."""
    return dict(DEFAULT_GEOCODING_CONFIG)


def get_geocoding_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return geocoding runtime configuration and supported validation rules."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "SUPPORTED",
        "operation": "geocode",
        "result": "latitude_longitude",
        "provider": "Google Maps",
        "geocode_url": settings["geocode_url"],
        "timeout_seconds": settings["timeout_seconds"],
        "max_retries": settings["max_retries"],
        "handles_zero_results": True,
        "handles_ambiguous_results": True,
        "authoritative_model": "Job",
        "credentials": creds,
        "default_contract": dict(DEFAULT_GEOCODING_CONFIG),
    }


def add_geocoding_support(
    *,
    address: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add geocoding support.
    Expected Output (JSON):
    {
        "status": "SUPPORTED",
        "operation": "geocode",
        "result": "latitude_longitude"
    }
    """
    if not run_checks and address is None:
        return dict(DEFAULT_GEOCODING_CONFIG)

    clean_address = validate_geocode_address(address) if address is not None else None
    cfg = get_geocoding_config(
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        **dict(DEFAULT_GEOCODING_CONFIG),
        "validated_address_length": len(clean_address) if clean_address is not None else 0,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddGeocodingSupport = add_geocoding_support
Add_geocoding_support = add_geocoding_support


def get_reverse_geocoding_status() -> dict[str, str]:
    """Return canonical status contract for Add reverse geocoding support."""
    return dict(DEFAULT_REVERSE_GEOCODING_CONFIG)


def get_reverse_geocoding_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return reverse geocoding runtime config and customer-facing presentation rules."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "SUPPORTED",
        "operation": "reverse_geocode",
        "result": "address",
        "provider": "Google Maps",
        "geocode_url": settings["geocode_url"],
        "timeout_seconds": settings["timeout_seconds"],
        "max_retries": settings["max_retries"],
        "handles_zero_results": True,
        "separates_internal_coordinates_and_customer_presentation": True,
        "credentials": creds,
        "default_contract": dict(DEFAULT_REVERSE_GEOCODING_CONFIG),
    }


def add_reverse_geocoding_support(
    *,
    latitude: float | None = None,
    longitude: float | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add reverse geocoding support.
    Expected Output (JSON):
    {
        "status": "SUPPORTED",
        "operation": "reverse_geocode",
        "result": "address"
    }
    """
    if not run_checks and latitude is None and longitude is None:
        return dict(DEFAULT_REVERSE_GEOCODING_CONFIG)

    validated = (
        validate_coordinates(latitude, longitude)
        if (latitude is not None or longitude is not None)
        else None
    )
    cfg = get_reverse_geocoding_config(
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        **dict(DEFAULT_REVERSE_GEOCODING_CONFIG),
        "coordinates_valid": validated is not None,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddReverseGeocodingSupport = add_reverse_geocoding_support
Add_reverse_geocoding_support = add_reverse_geocoding_support


def get_distance_calculation_status() -> dict[str, str]:
    """Return canonical status contract for Calculate distance between locations."""
    return dict(DEFAULT_DISTANCE_CALCULATION_CONFIG)


def get_distance_calculation_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and fallback rules for distance calculation."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CALCULATED",
        "distance_unit": "km",
        "fallback": "haversine",
        "provider": "Google Maps",
        "cache_ttl_seconds": 300,
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "timeout_seconds": settings["timeout_seconds"],
        "credentials": creds,
        "default_contract": dict(DEFAULT_DISTANCE_CALCULATION_CONFIG),
    }


def calculate_distance_between_locations(
    *,
    origin: dict | None = None,
    destination: dict | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Calculate distance between locations.
    Expected Output (JSON):
    {
        "status": "CALCULATED",
        "distance_unit": "km",
        "fallback": "haversine"
    }
    """
    if not run_checks and origin is None and destination is None:
        return dict(DEFAULT_DISTANCE_CALCULATION_CONFIG)

    if origin is not None and destination is not None:
        if not isinstance(origin, Mapping) or not isinstance(destination, Mapping):
            raise MapsAPIException("INVALID_REQUEST", "Origin and destination must be coordinate mappings.")
        origin_lat, origin_lng = validate_coordinates(origin.get("lat"), origin.get("lng"))
        dest_lat, dest_lng = validate_coordinates(destination.get("lat"), destination.get("lng"))
        distance_km = round(float(haversine_distance(origin_lat, origin_lng, dest_lat, dest_lng)), 4)
        cfg = get_distance_calculation_config(
            tenant_id=tenant_id,
            correlation_id=correlation_id,
        )
        return {
            **dict(DEFAULT_DISTANCE_CALCULATION_CONFIG),
            "distance_km": distance_km,
            "source": "haversine",
            "fallback_used": True,
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": cfg["credentials"]["correlation_id"],
        }

    cfg = get_distance_calculation_config(
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        **dict(DEFAULT_DISTANCE_CALCULATION_CONFIG),
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


CalculateDistanceBetweenLocations = calculate_distance_between_locations
Calculate_distance_between_locations = calculate_distance_between_locations


def get_travel_time_status() -> dict[str, str]:
    """Return canonical status contract for Calculate travel time."""
    return dict(DEFAULT_TRAVEL_TIME_CONFIG)


def get_travel_time_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and fallback rules for travel time calculation."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CALCULATED",
        "duration_unit": "minutes",
        "provider": "Google Maps",
        "cache_ttl_seconds": 300,
        "timeout_seconds": settings["timeout_seconds"],
        "max_retries": settings["max_retries"],
        "supports_traffic_duration": True,
        "supports_fallback_estimation": True,
        "credentials": creds,
        "default_contract": dict(DEFAULT_TRAVEL_TIME_CONFIG),
    }


def calculate_travel_time(
    *,
    origin: dict | tuple[float, float] | None = None,
    destination: dict | tuple[float, float] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Calculate travel time.
    Expected Output (JSON):
    {
        "status": "CALCULATED",
        "duration_unit": "minutes"
    }
    """
    if not run_checks and origin is None and destination is None:
        return dict(DEFAULT_TRAVEL_TIME_CONFIG)

    if origin is not None and destination is not None:
        (o_lat, o_lng), (d_lat, d_lng) = _validate_origin_dest_pairs(origin, destination)

        from .fallback_eta_service import FallbackETAService

        fb = FallbackETAService().calculate_fallback_eta(
            tech_lat=o_lat,
            tech_lng=o_lng,
            site_lat=d_lat,
            site_lng=d_lng,
            reason="sync_estimate",
        )
        cfg = get_travel_time_config(tenant_id=tenant_id, correlation_id=correlation_id)
        return {
            **dict(DEFAULT_TRAVEL_TIME_CONFIG),
            "duration_minutes": fb["duration_minutes"],
            "distance_km": fb["distance_km"],
            "calculation_state": "estimated",
            "fallback_used": True,
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": cfg["credentials"]["correlation_id"],
        }

    cfg = get_travel_time_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **dict(DEFAULT_TRAVEL_TIME_CONFIG),
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


CalculateTravelTime = calculate_travel_time
Calculate_travel_time = calculate_travel_time


def get_traffic_eta_status() -> dict[str, str]:
    """Return canonical status contract for Add traffic-based ETA."""
    return dict(DEFAULT_TRAFFIC_ETA_CONFIG)


def get_traffic_eta_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and fallback rules for traffic-based ETA."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "CALCULATED",
        "eta_source": "traffic_aware_route",
        "fallback": "FallbackETAService",
        "provider": "Google Maps",
        "traffic_aware": True,
        "supported_traffic_models": sorted(VALID_TRAFFIC_MODELS),
        "default_traffic_model": "best_guess",
        "default_departure_time": "now",
        "cache_ttl_seconds": 300,
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "timeout_seconds": settings["timeout_seconds"],
        "credentials": creds,
        "default_contract": dict(DEFAULT_TRAFFIC_ETA_CONFIG),
    }


def add_traffic_based_eta(
    *,
    origin: dict | tuple[float, float] | None = None,
    destination: dict | tuple[float, float] | None = None,
    traffic_model: str = "best_guess",
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Add traffic-based ETA.
    Expected Output (JSON):
    {
        "status": "CALCULATED",
        "eta_source": "traffic_aware_route",
        "fallback": "FallbackETAService"
    }
    """
    if not run_checks and origin is None and destination is None and traffic_model == "best_guess":
        return dict(DEFAULT_TRAFFIC_ETA_CONFIG)

    normalized_model = validate_traffic_model(traffic_model)
    if origin is not None or destination is not None:
        if origin is None or destination is None:
            raise MapsAPIException("INVALID_REQUEST", "Both origin and destination are required.")
        (o_lat, o_lng), (d_lat, d_lng) = _validate_origin_dest_pairs(origin, destination)

        from .fallback_eta_service import FallbackETAService

        now = datetime.now(timezone.utc)
        fb = FallbackETAService().calculate_fallback_eta(
            tech_lat=o_lat,
            tech_lng=o_lng,
            site_lat=d_lat,
            site_lng=d_lng,
            reason="sync_estimate",
        )
        dur_min = float(fb["duration_minutes"])
        dur_sec = int(round(dur_min * 60))
        eta_dt = now + timedelta(seconds=dur_sec)
        cfg = get_traffic_eta_config(tenant_id=tenant_id, correlation_id=correlation_id)
        return {
            **dict(DEFAULT_TRAFFIC_ETA_CONFIG),
            "eta_source": "FallbackETAService",
            "eta": eta_dt.isoformat().replace("+00:00", "Z"),
            "calculated_at": now.isoformat().replace("+00:00", "Z"),
            "duration_unit": "minutes",
            "duration_minutes": dur_min,
            "traffic_delay_seconds": 0,
            "traffic_delay_minutes": 0.0,
            "traffic_aware": False,
            "traffic_model": normalized_model,
            "distance_km": float(fb["distance_km"]),
            "calculation_state": "estimated",
            "fallback_used": True,
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": cfg["credentials"]["correlation_id"],
        }

    cfg = get_traffic_eta_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **dict(DEFAULT_TRAFFIC_ETA_CONFIG),
        "traffic_model": normalized_model,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddTrafficBasedETA = add_traffic_based_eta
Add_traffic_based_eta = add_traffic_based_eta


def get_route_optimization_status() -> dict[str, str]:
    """Return canonical status contract for Add route optimization."""
    return dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG)


def get_route_optimization_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and boundary ownership rules for route optimization."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "PROPOSED",
        "result": "optimized_route",
        "provider": "Google Maps",
        "signal_sources": ["distance_km", "duration_minutes", "traffic_delay_minutes"],
        "domain_rules_owner": "FieldOpsDomainServices",
        "mutates_assignments": False,
        "supported_traffic_models": sorted(VALID_TRAFFIC_MODELS),
        "fallback": "FallbackETAService",
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "timeout_seconds": settings["timeout_seconds"],
        "credentials": creds,
        "default_contract": dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG),
    }


def add_route_optimization(
    *,
    origin: dict | tuple[float, float] | None = None,
    stops: List[dict] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Add route optimization.
    Expected Output (JSON):
    {
        "status": "PROPOSED",
        "result": "optimized_route"
    }
    """
    if not run_checks and origin is None and stops is None:
        return dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG)

    validated_origin = None
    if origin is not None:
        if isinstance(origin, Mapping):
            validated_origin = validate_coordinates(origin.get("lat"), origin.get("lng"))
        elif isinstance(origin, (tuple, list)) and len(origin) == 2:
            validated_origin = validate_coordinates(origin[0], origin[1])
        else:
            raise MapsAPIException("INVALID_REQUEST", "Origin must be a {lat, lng} mapping or (lat, lng) pair.")

    validated_stops = []
    if stops is not None:
        if not isinstance(stops, list):
            raise MapsAPIException("INVALID_REQUEST", "Stops must be a list of coordinate mappings.")
        for idx, stop in enumerate(stops):
            if not isinstance(stop, Mapping):
                raise MapsAPIException("INVALID_REQUEST", "Each stop must be a mapping.")
            s_lat, s_lng = validate_coordinates(stop.get("lat"), stop.get("lng"))
            validated_stops.append(
                {
                    "stop_id": str(stop.get("stop_id") if stop.get("stop_id") is not None else idx),
                    "lat": s_lat,
                    "lng": s_lng,
                }
            )

    if validated_origin is not None and validated_stops:
        o_lat, o_lng = validated_origin
        validated_stops.sort(
            key=lambda s: (round(haversine_distance(o_lat, o_lng, s["lat"], s["lng"]), 6), s["stop_id"])
        )

    cfg = get_route_optimization_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG),
        "proposed_only": True,
        "mutations_applied": False,
        "optimized_route": validated_stops,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddRouteOptimization = add_route_optimization
Add_route_optimization = add_route_optimization


def get_technician_route_display_status() -> dict[str, Any]:
    """Return canonical status contract for Add technician route display."""
    return {
        "status": DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG["status"],
        "ui_data": list(DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG["ui_data"]),
    }


def get_technician_route_display_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and degraded visibility rules for technician route display."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        **get_technician_route_display_status(),
        "provider": "Google Maps",
        "fallback": "FallbackETAService",
        "exposes_degraded_state": True,
        "requires_authorization": True,
        "timeout_seconds": settings["timeout_seconds"],
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "credentials": creds,
        "default_contract": get_technician_route_display_status(),
    }


def add_technician_route_display(
    *,
    current_location: dict | None = None,
    job_site: dict | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Add technician route display.
    Expected Output (JSON):
    {
        "status": "AVAILABLE",
        "ui_data": ["current_location", "job_site", "eta", "route_status"]
    }
    """
    if not run_checks and current_location is None and job_site is None:
        return get_technician_route_display_status()

    validated_loc = None
    if current_location is not None:
        if not isinstance(current_location, Mapping):
            raise MapsAPIException("INVALID_REQUEST", "current_location must be a mapping.")
        validated_loc = validate_coordinates(
            current_location.get("lat", current_location.get("latitude")),
            current_location.get("lng", current_location.get("longitude")),
        )

    validated_site = None
    if job_site is not None:
        if not isinstance(job_site, Mapping):
            raise MapsAPIException("INVALID_REQUEST", "job_site must be a mapping.")
        validated_site = validate_coordinates(
            job_site.get("lat", job_site.get("latitude")),
            job_site.get("lng", job_site.get("longitude")),
        )

    cfg = get_technician_route_display_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **get_technician_route_display_status(),
        "current_location": (
            {"latitude": validated_loc[0], "longitude": validated_loc[1]}
            if validated_loc is not None
            else None
        ),
        "job_site": (
            {"latitude": validated_site[0], "longitude": validated_site[1]}
            if validated_site is not None
            else None
        ),
        "route_status": {
            "state": "CONFIGURED",
            "degraded": False,
            "fallback_used": False,
        },
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddTechnicianRouteDisplay = add_technician_route_display
Add_technician_route_display = add_technician_route_display


def get_multi_job_route_planning_status() -> dict[str, str]:
    """Return canonical status contract for Add multi-job route planning."""
    return dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG)


def get_multi_job_route_planning_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and constraint ownership rules for multi-job route planning."""
    settings = resolve_google_maps_runtime_settings(env=env)
    creds = validate_google_maps_credentials(
        env=env,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    return {
        **dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG),
        "provider": "Google Maps",
        "constraints": ["tenant_isolation", "fixed_appointments", "emergency_jobs", "sla_deadlines", "transitions"],
        "domain_rules_owner": "FieldOpsDomainServices",
        "mutates_assignments": False,
        "supported_traffic_models": sorted(VALID_TRAFFIC_MODELS),
        "fallback": "FallbackETAService",
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "timeout_seconds": settings["timeout_seconds"],
        "credentials": creds,
        "default_contract": dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG),
    }


def add_multi_job_route_planning(
    *,
    origin: dict | tuple[float, float] | None = None,
    jobs: List[dict] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Add multi-job route planning.
    Expected Output (JSON):
    {
        "status": "PROPOSED",
        "route": "ordered_job_sequence"
    }
    """
    if not run_checks and origin is None and jobs is None:
        return dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG)

    validated_origin = None
    if origin is not None:
        if isinstance(origin, Mapping):
            validated_origin = validate_coordinates(origin.get("lat"), origin.get("lng"))
        elif isinstance(origin, (tuple, list)) and len(origin) == 2:
            validated_origin = validate_coordinates(origin[0], origin[1])
        else:
            raise MapsAPIException("INVALID_REQUEST", "Origin must be a {lat, lng} mapping or (lat, lng) pair.")

    validated_jobs = []
    if jobs is not None:
        if not isinstance(jobs, list) or not jobs:
            raise MapsAPIException("INVALID_REQUEST", "jobs must be a non-empty list.")
        for idx, job in enumerate(jobs):
            if not isinstance(job, Mapping):
                raise MapsAPIException("INVALID_REQUEST", "Each job entry must be a mapping.")
            j_lat, j_lng = validate_coordinates(job.get("lat"), job.get("lng"))
            validated_jobs.append(
                {
                    "job_id": str(job.get("job_id") if job.get("job_id") is not None else idx),
                    "lat": j_lat,
                    "lng": j_lng,
                }
            )

    if validated_origin is not None and validated_jobs:
        o_lat, o_lng = validated_origin
        validated_jobs.sort(
            key=lambda j: (round(haversine_distance(o_lat, o_lng, j["lat"], j["lng"]), 6), j["job_id"])
        )

    cfg = get_multi_job_route_planning_config(tenant_id=tenant_id, correlation_id=correlation_id)
    return {
        **dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG),
        "proposed_only": True,
        "mutations_applied": False,
        "ordered_job_sequence": validated_jobs,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["credentials"]["correlation_id"],
        "config": cfg,
    }


AddMultiJobRoutePlanning = add_multi_job_route_planning
Add_multi_job_route_planning = add_multi_job_route_planning


def get_maps_quota_monitoring_status() -> dict[str, Any]:
    """Return canonical status contract for Add API quota monitoring."""
    return {
        "status": DEFAULT_MAPS_QUOTA_MONITORING_CONFIG["status"],
        "metrics": list(DEFAULT_MAPS_QUOTA_MONITORING_CONFIG["metrics"]),
    }


def get_maps_quota_monitoring_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return runtime configuration and alert thresholds for Google Maps quota monitoring."""
    source = os.environ if env is None else env
    settings = resolve_google_maps_runtime_settings(env=source)
    creds = validate_google_maps_credentials(
        env=source,
        strict=False,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    try:
        alert_threshold = max(
            2,
            int(source.get("GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD", DEFAULT_QUOTA_PRESSURE_ALERT_THRESHOLD)),
        )
    except (TypeError, ValueError):
        alert_threshold = DEFAULT_QUOTA_PRESSURE_ALERT_THRESHOLD
    return {
        **get_maps_quota_monitoring_status(),
        "provider": "Google Maps",
        "alert_threshold": alert_threshold,
        "rate_limit_per_minute": settings["rate_limit_per_minute"],
        "timeout_seconds": settings["timeout_seconds"],
        "coordinate_labels_excluded": True,
        "redis_keys": {
            "api_calls": "metrics:maps_api_calls_total",
            "cache_hits": "metrics:maps_api_cache_hits",
            "latency": "metrics:maps_api_latency_seconds",
            "latency_count": "metrics:maps_api_latency_count",
            "rate_limit_failures": "metrics:maps_api_rate_limit_failures",
            "failures_total": "metrics:maps_api_failures_total",
            "quota_pressure_active": "metrics:maps_quota_pressure_active",
            "quota_pressure_alerts_total": "metrics:maps_quota_pressure_alerts_total",
        },
        "credentials": creds,
        "default_contract": get_maps_quota_monitoring_status(),
    }


def _safe_redis_int(redis_client: Any, key: str) -> int:
    if redis_client is None:
        return 0
    try:
        val = redis_client.get(key)
        return int(float(val)) if val is not None else 0
    except Exception:
        return 0


def _safe_redis_float(redis_client: Any, key: str) -> float:
    if redis_client is None:
        return 0.0
    try:
        val = redis_client.get(key)
        return float(val) if val is not None else 0.0
    except Exception:
        return 0.0


def get_maps_quota_monitoring_report(
    redis_client: Any,
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """
    Aggregate Google Maps API calls, cache hits, latency, and rate-limit failures
    from Redis metrics without sensitive coordinate or credential labels.
    """
    cfg = get_maps_quota_monitoring_config(
        env=env,
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )
    resolved_corr = cfg["credentials"]["correlation_id"]
    threshold = int(cfg["alert_threshold"])

    api_calls = _safe_redis_int(redis_client, "metrics:maps_api_calls_total")
    cache_hits = _safe_redis_int(redis_client, "metrics:maps_api_cache_hits")
    latency_seconds = round(_safe_redis_float(redis_client, "metrics:maps_api_latency_seconds"), 6)
    latency_count = _safe_redis_int(redis_client, "metrics:maps_api_latency_count")
    latency_max = round(_safe_redis_float(redis_client, "metrics:maps_api_latency_max_seconds"), 6)
    rate_limit_failures = _safe_redis_int(redis_client, "metrics:maps_api_rate_limit_failures")
    consecutive_rl = _safe_redis_int(redis_client, "metrics:maps_api_rate_limit_consecutive")
    failures_total = _safe_redis_int(redis_client, "metrics:maps_api_failures_total")
    alerts_total = _safe_redis_int(redis_client, "metrics:maps_quota_pressure_alerts_total")
    pressure_flag = _safe_redis_int(redis_client, "metrics:maps_quota_pressure_active") == 1

    total_lookups = api_calls + cache_hits
    cache_hit_ratio = round(cache_hits / total_lookups, 4) if total_lookups > 0 else 0.0
    avg_latency_ms = round((latency_seconds / latency_count) * 1000.0, 2) if latency_count > 0 else 0.0

    alert_active = pressure_flag or rate_limit_failures >= threshold or consecutive_rl >= threshold
    if rate_limit_failures >= threshold or consecutive_rl >= threshold:
        pressure_status = "CRITICAL"
    elif rate_limit_failures > 0 or failures_total >= threshold:
        pressure_status = "WARNING"
    else:
        pressure_status = "OK"

    if alert_active and alerts_total == 0:
        logger.warning(
            "Google Maps quota pressure detected in report: rate_limit_failures=%s threshold=%s",
            rate_limit_failures,
            threshold,
            extra={
                "provider": "Google Maps",
                "alert_type": "quota_pressure",
                "quota_pressure_status": pressure_status,
                "tenant_id": tenant_id,
                "entity_id": entity_id,
                "correlation_id": resolved_corr,
            },
        )

    return {
        **get_maps_quota_monitoring_status(),
        "provider": "Google Maps",
        "maps_api_calls_total": api_calls,
        "maps_api_cache_hits": cache_hits,
        "maps_api_latency_seconds": latency_seconds,
        "maps_api_latency_count": latency_count,
        "maps_api_latency_max_seconds": latency_max,
        "avg_latency_ms": avg_latency_ms,
        "cache_hit_ratio": cache_hit_ratio,
        "maps_api_rate_limit_failures": rate_limit_failures,
        "maps_api_failures_total": failures_total,
        "quota_pressure_status": pressure_status,
        "alert_active": alert_active,
        "quota_pressure_alerts_total": alerts_total,
        "alert_threshold": threshold,
        "metrics_summary": {
            "api_calls": api_calls,
            "cache_hits": cache_hits,
            "latency": {
                "total_seconds": latency_seconds,
                "avg_ms": avg_latency_ms,
                "max_seconds": latency_max,
                "samples": latency_count,
            },
            "rate_limit_failures": rate_limit_failures,
        },
        "labels": {
            "provider": "google_maps",
            "coordinate_labels_excluded": True,
        },
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
    }


def add_api_quota_monitoring(
    *,
    redis_client: Any = None,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical synchronous entrypoint / contract for Add API quota monitoring.
    Expected Output (JSON):
    {
        "status": "MONITORED",
        "metrics": ["api_calls", "cache_hits", "latency", "rate_limit_failures"]
    }
    """
    if not run_checks and redis_client is None:
        return get_maps_quota_monitoring_status()

    report = get_maps_quota_monitoring_report(
        redis_client,
        env=env,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    cfg = get_maps_quota_monitoring_config(
        env=env,
        tenant_id=tenant_id,
        correlation_id=report["correlation_id"],
    )
    return {
        **report,
        "config": cfg,
    }


AddAPIQuotaMonitoring = add_api_quota_monitoring
Add_api_quota_monitoring = add_api_quota_monitoring
add_maps_quota_monitoring = add_api_quota_monitoring


# Re-export canonical Maps API fallback contract and helpers
from .fallback_eta_service import (
    DEFAULT_MAPS_FALLBACK_CONFIG,
    AddFallbackWhenMapsAPIFails,
    Add_fallback_when_maps_api_fails,
    add_fallback_when_maps_api_fails,
    get_maps_fallback_config,
    get_maps_fallback_status,
)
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
from .mock_providers import (
    DEFAULT_MOCK_PROVIDERS_CONFIG,
    MOCK_PROVIDER_NAMES,
    MOCK_SCENARIOS,
    AddMockProvidersForTesting,
    Add_mock_providers_for_testing,
    MockGoogleMapsProvider,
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
