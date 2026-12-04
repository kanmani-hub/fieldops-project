from typing import Any, List, Optional

from .google_maps_client import (
    AddRouteOptimization,
    Add_route_optimization,
    CalculateDistanceBetweenLocations,
    Calculate_distance_between_locations,
    DEFAULT_DISTANCE_CALCULATION_CONFIG,
    DEFAULT_ROUTE_OPTIMIZATION_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    add_route_optimization,
    calculate_distance_between_locations,
    get_distance_calculation_config,
    get_distance_calculation_status,
    get_route_optimization_config,
    get_route_optimization_status,
)
from .ola_map_client import OlaMapsClient


class DistanceScoringService:
    async def calculate_distance(
        self,
        origin: dict,
        dest: dict,
        redis_client,
        *,
        tenant_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Calculate normalized distance in km via GoogleMapsClient with cache and Haversine fallback."""
        client = GoogleMapsClient(
            redis_client,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        return await client.calculate_distance_with_metadata(
            origin,
            dest,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )

    async def calculate_distance_score(
        self,
        job_loc: dict,
        tech_locs: List[dict],
        redis_client,
        *,
        tenant_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> List[dict]:
        maps_client = GoogleMapsClient(
            redis_client,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        results = []

        for t in tech_locs:
            tech_loc = {"lat": t.get("lat", 0), "lng": t.get("lng", 0)}

            # Fetch distance in km (validates coordinates, uses cache, rate limiter, CB, and Haversine fallback)
            distance_info = await maps_client.calculate_distance_with_metadata(
                job_loc,
                tech_loc,
                tenant_id=tenant_id,
                entity_id=str(t.get("id")) if t.get("id") is not None else entity_id,
                correlation_id=correlation_id,
            )
            distance_km = float(distance_info["distance_km"])

            # Distance scoring formula: 0km = 100, 50km = 50, 100km = 0, >100km = 0
            if distance_km > 100:
                score = 0.0
            else:
                score = round(100 - (distance_km / 100 * 100), 2)

            results.append(
                {
                    "id": t["id"],
                    "score": score,
                    "distance_km": round(distance_km, 2),
                    "distance_unit": "km",
                    "source": distance_info["source"],
                    "fallback_used": distance_info["fallback_used"],
                }
            )

        return results

    async def calculate_route_signals(
        self,
        origin: dict | tuple[float, float],
        stops: List[dict],
        redis_client,
        *,
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        reverse_direction: bool = False,
        tenant_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        maps_client: Optional[GoogleMapsClient] = None,
    ) -> List[dict[str, Any]]:
        """
        Compute normalized distance and travel-time signals from origin to candidate stops
        using the existing GoogleMapsClient boundary and safe fallback estimator.
        """
        client = maps_client if maps_client is not None else GoogleMapsClient(
            redis_client,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        raw_signals = await client.get_route_signals_batch(
            origin,
            stops,
            traffic_model=traffic_model,
            allow_fallback=allow_fallback,
            reverse_direction=reverse_direction,
            tenant_id=tenant_id,
            entity_id=entity_id,
            correlation_id=correlation_id,
        )
        for item in raw_signals:
            dist_km = float(item["distance_km"])
            item["distance_score"] = 0.0 if dist_km > 100 else round(100 - (dist_km / 100 * 100), 2)
            item["distance_unit"] = "km"
            item["duration_unit"] = "minutes"
        return raw_signals
