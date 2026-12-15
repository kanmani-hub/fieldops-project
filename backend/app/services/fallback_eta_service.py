import math
import re
from datetime import datetime, timezone, timedelta
from typing import Any


DEFAULT_MAPS_FALLBACK_CONFIG: dict[str, str] = {
    "status": "FALLBACK_ENABLED",
    "distance_fallback": "haversine",
    "eta_fallback": "FallbackETAService",
    "confidence": "LOW",
}

_FALLBACK_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)
_FALLBACK_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b")


def _sanitize_fallback_reason(reason: object) -> str:
    text = str(reason or "maps_unavailable").strip() or "maps_unavailable"
    text = _FALLBACK_KEY_PARAM_RE.sub(r"\1***", text)
    text = _FALLBACK_GOOGLE_KEY_RE.sub("AIza***", text)
    return text[:200]


class FallbackETAService:
    EARTH_RADIUS_KM = 6371.0
    URBAN_SPEED_KMH = 30.0
    HIGHWAY_SPEED_KMH = 60.0
    URBAN_BUFFER_MIN = 5
    HIGHWAY_BUFFER_MIN = 2
    URBAN_THRESHOLD_KM = 5.0

    def calculate_haversine_distance(self, lat1: float, lng1: float, lat2: float, lng2: float) -> float:
        for val in (lat1, lng1, lat2, lng2):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError("Coordinates must be finite numeric values.")
        if not (-90.0 <= float(lat1) <= 90.0 and -90.0 <= float(lat2) <= 90.0 and -180.0 <= float(lng1) <= 180.0 and -180.0 <= float(lng2) <= 180.0):
            raise ValueError("Coordinates out of valid latitude/longitude bounds.")

        lat1_rad = math.radians(lat1)
        lat2_rad = math.radians(lat2)
        delta_lat = math.radians(lat2 - lat1)
        delta_lng = math.radians(lng2 - lng1)

        a = (
            math.sin(delta_lat / 2) ** 2
            + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lng / 2) ** 2
        )
        a = max(0.0, min(1.0, a))
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

        return self.EARTH_RADIUS_KM * c

    def calculate_fallback_eta(
        self,
        tech_lat: float,
        tech_lng: float,
        site_lat: float,
        site_lng: float,
        reason: str,
        *,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        distance_km = self.calculate_haversine_distance(tech_lat, tech_lng, site_lat, site_lng)
        safe_reason = _sanitize_fallback_reason(reason)

        # Speed and buffer selection
        if distance_km < self.URBAN_THRESHOLD_KM:
            speed_kmh = self.URBAN_SPEED_KMH
            buffer_min = self.URBAN_BUFFER_MIN
            route_type = "urban"
        else:
            speed_kmh = self.HIGHWAY_SPEED_KMH
            buffer_min = self.HIGHWAY_BUFFER_MIN
            route_type = "highway"

        # Duration calculation
        duration_hours = distance_km / speed_kmh
        duration_minutes = (duration_hours * 60) + buffer_min
        duration_seconds = int(duration_minutes * 60)

        eta = datetime.now(timezone.utc) + timedelta(seconds=duration_seconds)

        result: dict[str, Any] = {
            "status": "estimated",
            "duration_unit": "minutes",
            "eta": eta.isoformat().replace("+00:00", "Z"),
            "duration_minutes": round(duration_minutes, 1),
            "distance_km": round(distance_km, 1),
            "distance_fallback": "haversine",
            "eta_fallback": "FallbackETAService",
            "route_type": route_type,
            "average_speed_kmh": int(speed_kmh),
            "buffer_minutes": int(buffer_min),
            "confidence": "low",
            "confidence_level": "LOW",
            "provider_verified": False,
            "traffic_aware": False,
            "fallback_used": True,
            "fallback_reason": safe_reason,
            "disclaimer": "ETA is estimated using straight-line distance. Actual arrival may vary due to traffic and route conditions.",
        }
        if tenant_id is not None:
            result["tenant_id"] = tenant_id
        if entity_id is not None:
            result["entity_id"] = entity_id
        if correlation_id is not None:
            result["correlation_id"] = correlation_id
        return result


def get_maps_fallback_status() -> dict[str, str]:
    """Return canonical status contract for Add fallback when Maps API fails."""
    return dict(DEFAULT_MAPS_FALLBACK_CONFIG)


def get_maps_fallback_config(
    *,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return fallback triggers and confidence guarantees when Google Maps API fails."""
    return {
        **dict(DEFAULT_MAPS_FALLBACK_CONFIG),
        "provider_verified": False,
        "traffic_aware": False,
        "triggers": [
            "missing_api_key",
            "circuit_breaker_open",
            "rate_limit_exceeded",
            "http_429",
            "maps_timeout",
            "maps_error",
            "over_query_limit",
        ],
        "tenant_id": tenant_id,
        "correlation_id": correlation_id,
        "default_contract": dict(DEFAULT_MAPS_FALLBACK_CONFIG),
    }


def add_fallback_when_maps_api_fails(
    *,
    origin: tuple[float, float] | dict | None = None,
    destination: tuple[float, float] | dict | None = None,
    reason: str = "maps_unavailable",
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add fallback when Maps API fails.
    Expected Output (JSON):
    {
        "status": "FALLBACK_ENABLED",
        "distance_fallback": "haversine",
        "eta_fallback": "FallbackETAService",
        "confidence": "LOW"
    }
    """
    if not run_checks and origin is None and destination is None:
        return dict(DEFAULT_MAPS_FALLBACK_CONFIG)

    if origin is not None and destination is not None:
        o_lat = origin["lat"] if isinstance(origin, dict) else origin[0]
        o_lng = origin["lng"] if isinstance(origin, dict) else origin[1]
        d_lat = destination["lat"] if isinstance(destination, dict) else destination[0]
        d_lng = destination["lng"] if isinstance(destination, dict) else destination[1]
        fb = FallbackETAService().calculate_fallback_eta(
            tech_lat=o_lat,
            tech_lng=o_lng,
            site_lat=d_lat,
            site_lng=d_lng,
            reason=reason,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        return {
            **dict(DEFAULT_MAPS_FALLBACK_CONFIG),
            "distance_km": fb["distance_km"],
            "duration_minutes": fb["duration_minutes"],
            "eta": fb["eta"],
            "route_type": fb["route_type"],
            "provider_verified": False,
            "traffic_aware": False,
            "fallback_used": True,
            "fallback_reason": fb["fallback_reason"],
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": correlation_id,
        }

    return {
        **dict(DEFAULT_MAPS_FALLBACK_CONFIG),
        "config": get_maps_fallback_config(tenant_id=tenant_id, correlation_id=correlation_id),
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
    }


AddFallbackWhenMapsAPIFails = add_fallback_when_maps_api_fails
Add_fallback_when_maps_api_fails = add_fallback_when_maps_api_fails
