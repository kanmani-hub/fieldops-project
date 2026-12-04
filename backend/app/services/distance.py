from typing import Any, List, Optional

from .google_maps_client import (
    CalculateDistanceBetweenLocations,
    Calculate_distance_between_locations,
    DEFAULT_DISTANCE_CALCULATION_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    calculate_distance_between_locations,
    get_distance_calculation_config,
    get_distance_calculation_status,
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
