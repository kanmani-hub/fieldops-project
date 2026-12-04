import json
import uuid
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, List, Optional
from fastapi import HTTPException, status

from .. import models
from ..services.ola_map_client import OlaMapsClient, MapsAPIException
from .distance import DistanceScoringService
from .google_maps_client import (
    DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG,
    DEFAULT_ROUTE_OPTIMIZATION_CONFIG,
    DEFAULT_TECHNICIAN_ROUTE_DISPLAY_CONFIG,
    DEFAULT_TRAFFIC_ETA_CONFIG,
    DEFAULT_TRAVEL_TIME_CONFIG,
    VALID_TRAFFIC_MODELS,
    GoogleMapsClient,
    MapsAPIException as GoogleMapsAPIException,
    AddMultiJobRoutePlanning,
    Add_multi_job_route_planning,
    AddRouteOptimization,
    Add_route_optimization,
    AddTechnicianRouteDisplay,
    Add_technician_route_display,
    AddTrafficBasedETA,
    Add_traffic_based_eta,
    CalculateTravelTime,
    Calculate_travel_time,
    add_multi_job_route_planning,
    add_route_optimization,
    add_technician_route_display,
    add_traffic_based_eta,
    calculate_travel_time,
    get_multi_job_route_planning_config,
    get_multi_job_route_planning_status,
    get_route_optimization_config,
    get_route_optimization_status,
    get_technician_route_display_config,
    get_technician_route_display_status,
    get_traffic_eta_config,
    get_traffic_eta_status,
    get_travel_time_config,
    get_travel_time_status,
    validate_coordinates,
    validate_traffic_model,
)
from .fallback_eta_service import (
    DEFAULT_MAPS_FALLBACK_CONFIG,
    AddFallbackWhenMapsAPIFails,
    Add_fallback_when_maps_api_fails,
    FallbackETAService,
    add_fallback_when_maps_api_fails,
    get_maps_fallback_config,
    get_maps_fallback_status,
)

class ETAService:
    def __init__(self, db, redis_client, maps_client: OlaMapsClient | GoogleMapsClient | None = None):
        self.db = db
        self.redis = redis_client
        self.maps = maps_client if maps_client is not None else GoogleMapsClient(redis_client)

    async def calculate_eta(
        self,
        technician_id: str,
        job_id: int,
        *,
        traffic_model: str = "best_guess",
        tenant_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict:
        """
        Calculates real-time ETA for a technician to a job site based on latest GPS position.
        Caches predictions in Redis for 30 seconds.
        """
        try:
            normalized_model = validate_traffic_model(traffic_model)
        except GoogleMapsAPIException as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=exc.message,
            ) from exc

        resolved_corr = correlation_id or str(uuid.uuid4())
        cache_key = (
            f"eta:{technician_id}:{job_id}:{normalized_model}"
            if normalized_model != "best_guess"
            else f"eta:{technician_id}:{job_id}"
        )

        # 1. Check Redis cache (only when tenant_id isn't conflicting or validate cached tenant_id)
        if self.redis:
            try:
                cached = self.redis.get(cache_key)
                if cached:
                    parsed = json.loads(cached)
                    if tenant_id is None or parsed.get("tenant_id") in (None, tenant_id):
                        return parsed
                cached_fallback = self.redis.get(f"eta:fallback:{technician_id}:{job_id}")
                if cached_fallback:
                    parsed_fb = json.loads(cached_fallback)
                    if tenant_id is None or parsed_fb.get("tenant_id") in (None, tenant_id):
                        return parsed_fb
            except Exception:
                pass

        # 2. Fetch Job site coordinates
        job = self.db.query(models.Job).filter(models.Job.id == job_id).first()
        if not job or job.site_latitude is None or job.site_longitude is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job site coordinates not found"
            )

        if tenant_id is not None and str(job.tenant_id) != str(tenant_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tenant mismatch or access denied"
            )

        # 3. Fetch Technician and verify tenant isolation
        tech = self.db.query(models.Technician).filter(models.Technician.tech_id == technician_id).first()
        if not tech:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Technician not found: {technician_id}"
            )

        if tech.tenant_id != job.tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tenant mismatch or access denied"
            )

        # 4. Fetch latest GPS ping
        
        latest_gps = (
            self.db.query(models.GPSPing)
            .filter(
                models.GPSPing.technician_id == technician_id,
                models.GPSPing.tenant_id == tech.tenant_id,
                models.GPSPing.job_id == str(job_id),
            )
            .order_by(models.GPSPing.timestamp.desc())
            .first()
        )

        now = datetime.now(timezone.utc)

        # Missing GPS
        if latest_gps is None:
            return {
                "status": "unknown",
                "technician_id": str(technician_id),
                "job_id": str(job_id),
                "last_known_location": {
                    "latitude": None,
                    "longitude": None,
                },
                "message": "No recent GPS data available",
                "calculated_at": now.isoformat().replace("+00:00", "Z"),
            }

        ping_time = latest_gps.timestamp
        if ping_time.tzinfo is None:
            ping_time = ping_time.replace(tzinfo=timezone.utc)

        ping_age_seconds = (now - ping_time).total_seconds()
        is_stale = ping_age_seconds < 0 or ping_age_seconds > 300

        if is_stale:
            return {
                "status": "unknown",
                "technician_id": str(technician_id),
                "job_id": str(job_id),
                "last_known_location": {
                    "latitude": latest_gps.latitude,
                    "longitude": latest_gps.longitude,
                },
                "message": "No recent GPS data available - last ping is stale",
                "calculated_at": now.isoformat().replace("+00:00", "Z"),
            }

        # 5. Fetch route duration
              
    
        
        try:
            if isinstance(self.maps, GoogleMapsClient):
                route = await self.maps.get_route_duration(
                    latest_gps.latitude,
                    latest_gps.longitude,
                    job.site_latitude,
                    job.site_longitude,
                    traffic_model=normalized_model,
                    departure_time="now",
                    tenant_id=str(job.tenant_id),
                    entity_id=str(job_id),
                    correlation_id=resolved_corr,
                )
            else:
                route = await self.maps.get_route_duration(
                    latest_gps.latitude,
                    latest_gps.longitude,
                    job.site_latitude,
                    job.site_longitude,
                )
        except Exception as exc:
            reason = "maps_error"
            metric_reason = "error"
            if isinstance(exc, (MapsAPIException, GoogleMapsAPIException)):
                status_code = exc.status_code
                if status_code == "INVALID_REQUEST":
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=exc.message,
                    ) from exc
                if status_code == "maps_timeout":
                    reason = "maps_timeout"
                    metric_reason = "timeout"
                elif status_code in ("maps_quota", "OVER_QUERY_LIMIT"):
                    reason = "maps_quota"
                    metric_reason = "quota"
                elif status_code == "maps_unavailable":
                    reason = "maps_unavailable"
                    metric_reason = "error"
                else:
                    reason = "maps_error"
                    metric_reason = "error"
            elif isinstance(exc, asyncio.TimeoutError):
                reason = "maps_timeout"
                metric_reason = "timeout"

            fallback_service = FallbackETAService()
            fallback_res = fallback_service.calculate_fallback_eta(
                tech_lat=latest_gps.latitude,
                tech_lng=latest_gps.longitude,
                site_lat=job.site_latitude,
                site_lng=job.site_longitude,
                reason=reason
            )
            fallback_res["fallback_reason"] = reason
            fallback_res["status"] = "estimated"
            fallback_res["eta_source"] = "FallbackETAService"
            fallback_res["fallback_service"] = "FallbackETAService"
            fallback_res["distance_fallback"] = "haversine"
            fallback_res["eta_fallback"] = "FallbackETAService"
            fallback_res["confidence_level"] = "LOW"
            fallback_res["provider_verified"] = False
            fallback_res["duration_unit"] = "minutes"
            fallback_res["traffic_delay_seconds"] = 0
            fallback_res["traffic_delay_minutes"] = 0.0
            fallback_res["traffic_aware"] = False
            fallback_res["traffic_model"] = normalized_model
            fallback_res["tenant_id"] = str(job.tenant_id)
            fallback_res["correlation_id"] = resolved_corr
            fallback_res["technician_id"] = str(technician_id)
            fallback_res["job_id"] = str(job_id)
            fallback_now = datetime.now(timezone.utc)
            fallback_res["calculated_at"] = fallback_now.isoformat().replace("+00:00", "Z")
            fallback_res.setdefault(
                "eta",
                (fallback_now + timedelta(minutes=float(fallback_res["duration_minutes"])))
                .isoformat()
                .replace("+00:00", "Z"),
            )

            import logging
            logger = logging.getLogger("fieldops")
            logger.warning(
                "fallback_triggered",
                extra={
                    "reason": reason,
                    "technician_id": str(technician_id),
                    "job_id": str(job_id),
                    "estimated_duration": fallback_res["duration_minutes"]
                }
            )

            # Cache fallback longer due to lower accuracy
            fallback_key = f"eta:fallback:{technician_id}:{job_id}"
            if self.redis:
                try:
                    self.redis.setex(fallback_key, 60, json.dumps(fallback_res))
                    print(self.redis.get(fallback_key))
                except Exception:
                    pass

            # Metrics
            if self.redis:
                try:
                    self.redis.incr(f"metrics:fallback_eta_total:{metric_reason}")
                    print(metric_reason)
                except Exception:
                    pass

            return fallback_res

        # 6. Calculate ETA & Delay
        eta = now + timedelta(seconds=route["duration_in_traffic_seconds"])
        traffic_delay = route["duration_in_traffic_seconds"] - route["duration_seconds"]
        traffic_delay_seconds = max(0, int(traffic_delay))
        traffic_delay_minutes = round(traffic_delay_seconds / 60.0, 1)

        result = {
            "status": "calculated",
            "eta_source": "traffic_aware_route",
            "fallback_service": "FallbackETAService",
            "duration_unit": "minutes",
            "technician_id": str(technician_id),
            "job_id": str(job_id),
            "tenant_id": str(job.tenant_id),
            "correlation_id": resolved_corr,
            "eta": eta.isoformat().replace("+00:00", "Z"),
            "duration_minutes": round(route["duration_in_traffic_seconds"] / 60.0, 1),
            "base_duration_minutes": round(route["duration_seconds"] / 60.0, 1),
            "traffic_delay_seconds": traffic_delay_seconds,
            "traffic_delay_minutes": traffic_delay_minutes,
            "traffic_aware": False if route.get("fallback") else bool(route.get("traffic_aware", True)),
            "confidence": "LOW" if route.get("fallback") else "HIGH",
            "provider_verified": not bool(route.get("fallback", False)),
            "traffic_model": route.get("traffic_model", normalized_model),
            "distance_km": round(route["distance_meters"] / 1000.0, 1),
            "current_location": {
                "latitude": latest_gps.latitude,
                "longitude": latest_gps.longitude,
                "last_ping": latest_gps.timestamp.isoformat()
            },
            "job_site": {
                "latitude": job.site_latitude,
                "longitude": job.site_longitude,
                "address": job.site_address
            },
            "route_cached": route.get("cached", False)
        }

        if route.get("fallback"):
            result["fallback"] = True

        # Cache results in Redis with 30s TTL
        if self.redis:
            try:
                self.redis.setex(cache_key, 30, json.dumps(result))
            except Exception:
                pass

        return result

    async def calculate_batch_eta(self, technician_ids: List[str], job_id: int) -> List[dict]:
        """
        Calculates real-time ETAs for multiple technicians to a single job site.
        Supports up to 10 technicians.
        """
        if not technician_ids:
            return []

        results = [None] * len(technician_ids)
        cache_miss_indices = []
        gps_pings = {}

        # 1. Fetch Job
        job = self.db.query(models.Job).filter(models.Job.id == job_id).first()
        if not job or job.site_latitude is None or job.site_longitude is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job site coordinates not found"
            )

        # 2. Check Cache & retrieve pings
        for idx, tech_id in enumerate(technician_ids):
            cache_key = f"eta:{tech_id}:{job_id}"
            fallback_key = f"eta:fallback:{tech_id}:{job_id}"
            if self.redis:
                try:
                    cached = self.redis.get(cache_key)
                    if cached:
                        results[idx] = json.loads(cached)
                        continue
                    cached_fallback = self.redis.get(fallback_key)
                    if cached_fallback:
                        results[idx] = json.loads(cached_fallback)
                        continue
                except Exception:
                    pass

            # Fetch Technician
            tech = self.db.query(models.Technician).filter(models.Technician.tech_id == tech_id).first()
            if not tech:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Technician not found: {tech_id}"
                )

            # Tenant isolation check
            if tech.tenant_id != job.tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Tenant mismatch or access denied"
                )

            # Fetch latest GPS
            latest_gps = self.db.query(models.GPSPing).filter(
                models.GPSPing.technician_id == tech_id
            ).order_by(models.GPSPing.timestamp.desc()).first()

            now = datetime.now(timezone.utc)
            is_stale = False
            if latest_gps:
                ping_time = latest_gps.timestamp
                if ping_time.tzinfo is None:
                    ping_time = ping_time.replace(tzinfo=timezone.utc)
                is_stale = (now - ping_time).total_seconds() > 300

            fallback_service = FallbackETAService()

            res = fallback_service.calculate_fallback_eta(
            tech_lat=latest_gps.latitude if latest_gps else job.site_latitude,
            tech_lng=latest_gps.longitude if latest_gps else job.site_longitude,
            site_lat=job.site_latitude,
            site_lng=job.site_longitude,
            reason="gps_unavailable"
            )

            res["fallback_reason"] = "gps_unavailable"
            res["status"] = "estimated"
            res["technician_id"] = str(tech_id)
            res["job_id"] = str(job_id)
            res["calculated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            if latest_gps is None or is_stale:
                if self.redis:
                    try:
                        self.redis.setex(
                            f"eta:fallback:{tech_id}:{job_id}",
                            60,
                            json.dumps(res)
                        )
                    except Exception:
                        pass

                results[idx] = res
                continue

            gps_pings[idx] = latest_gps
            cache_miss_indices.append(idx)

        # 3. Query Distance Matrix for cache misses
        if cache_miss_indices:
            origins = [(gps_pings[idx].latitude, gps_pings[idx].longitude) for idx in cache_miss_indices]
            destinations = [(job.site_latitude, job.site_longitude)]

            try:
                routes = await self.maps.get_batch_route_durations(origins, destinations)

                # Calculate and populate result for each miss
                now = datetime.now(timezone.utc)
                for i, idx in enumerate(cache_miss_indices):
                    tech_id = technician_ids[idx]
                    latest_gps = gps_pings[idx]
                    route = routes[i]

                    eta = now + timedelta(seconds=route["duration_in_traffic_seconds"])
                    traffic_delay = route["duration_in_traffic_seconds"] - route["duration_seconds"]

                    res = {
                        "status": "calculated",
                        "technician_id": str(tech_id),
                        "job_id": str(job_id),
                        "eta": eta.isoformat().replace("+00:00", "Z"),
                        "duration_minutes": round(route["duration_in_traffic_seconds"] / 60.0, 1),
                        "distance_km": round(route["distance_meters"] / 1000.0, 1),
                        "current_location": {
                            "latitude": latest_gps.latitude,
                            "longitude": latest_gps.longitude,
                            "last_ping": latest_gps.timestamp.isoformat()
                        },
                        "job_site": {
                            "latitude": job.site_latitude,
                            "longitude": job.site_longitude,
                            "address": job.site_address
                        },
                        "route_cached": route.get("cached", False)
                    }

                    if traffic_delay > 0:
                        res["traffic_delay_minutes"] = round(traffic_delay / 60.0, 1)

                    if route.get("fallback"):
                        res["fallback"] = True

                    # Cache
                    pair_cache_key = f"eta:{tech_id}:{job_id}"
                    if self.redis:
                        try:
                            self.redis.setex(pair_cache_key, 30, json.dumps(res))
                        except Exception:
                            pass

                    results[idx] = res

            except Exception as exc:
                reason = "maps_error"
                metric_reason = "error"
                if isinstance(exc, MapsAPIException):
                    status_code = getattr(exc, "status_code", "")
                    if status_code == "maps_timeout":
                        reason = "maps_timeout"
                        metric_reason = "timeout"
                    elif status_code in ("maps_quota", "OVER_QUERY_LIMIT"):
                        reason = "maps_quota"
                        metric_reason = "quota"
                    elif status_code == "maps_unavailable":
                        reason = "maps_unavailable"
                        metric_reason = "error"
                    else:
                        reason = "maps_error"
                        metric_reason = "error"
                elif isinstance(exc, asyncio.TimeoutError):
                    reason = "maps_timeout"
                    metric_reason = "timeout"

                fallback_service = FallbackETAService()
                now_utc = datetime.now(timezone.utc)
                for idx in cache_miss_indices:
                    tech_id = technician_ids[idx]
                    gps = gps_pings[idx]
                    fallback_res = fallback_service.calculate_fallback_eta(
                        tech_lat=gps.latitude,
                        tech_lng=gps.longitude,
                        site_lat=job.site_latitude,
                        site_lng=job.site_longitude,
                        reason=reason
                    )
                    fallback_res["fallback_reason"] = reason
                    fallback_res["technician_id"] = str(tech_id)
                    fallback_res["status"] = "estimated"
                    fallback_res["job_id"] = str(job_id)
                    fallback_res["calculated_at"] = now_utc.isoformat().replace("+00:00", "Z")

                    import logging
                    logger = logging.getLogger("fieldops")
                    logger.warning(
                        "fallback_triggered",
                        extra={
                            "reason": reason,
                            "technician_id": str(tech_id),
                            "job_id": str(job_id),
                            "estimated_duration": fallback_res["duration_minutes"]
                        }
                    )

                    # Cache fallback longer due to lower accuracy
                    fallback_key = f"eta:fallback:{tech_id}:{job_id}"
                    if self.redis:
                        try:
                            self.redis.setex(fallback_key, 60, json.dumps(fallback_res))
                        except Exception:
                            pass

                    # Metrics
                    if self.redis:
                        try:
                            self.redis.incr(f"metrics:fallback_eta_total:{metric_reason}")
                        except Exception:
                            pass

                    results[idx] = fallback_res

        return results

    async def calculate_travel_time(
        self,
        *,
        technician_id: str,
        job_id: int,
        tenant_id: Optional[str] = None,
        allow_fallback: bool = True,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Calculate travel duration in minutes between technician GPS location and job site
        using the configured route client with stable duration metadata and fallback.
        """
        resolved_corr = correlation_id or str(uuid.uuid4())
        eta_res = await self.calculate_eta(
            technician_id,
            job_id,
            tenant_id=tenant_id,
            correlation_id=resolved_corr,
        )
        eta_status = str(eta_res.get("status") or "").lower()
        if eta_status == "unknown":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=eta_res.get("message") or "Technician GPS location unavailable",
            )
        if eta_status == "estimated" and not allow_fallback:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Travel time provider unavailable: {eta_res.get('fallback_reason', 'maps_unavailable')}",
            )
        is_fallback = eta_status == "estimated" or eta_res.get("fallback") is True
        return {
            "status": "CALCULATED",
            "duration_unit": "minutes",
            "duration_minutes": float(eta_res["duration_minutes"]),
            "traffic_delay_minutes": float(eta_res.get("traffic_delay_minutes") or 0.0),
            "distance_km": float(eta_res["distance_km"]),
            "eta": eta_res.get("eta"),
            "calculation_state": "estimated" if is_fallback else "calculated",
            "cached": bool(eta_res.get("route_cached", False)),
            "fallback_used": is_fallback,
            "fallback_reason": eta_res.get("fallback_reason") if is_fallback else None,
            "tenant_id": eta_res.get("tenant_id") or tenant_id,
            "technician_id": str(technician_id),
            "job_id": str(job_id),
            "correlation_id": eta_res.get("correlation_id") or resolved_corr,
        }

    async def calculate_traffic_based_eta(
        self,
        *,
        technician_id: str,
        job_id: int,
        traffic_model: str = "best_guess",
        tenant_id: Optional[str] = None,
        allow_fallback: bool = True,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Calculate traffic-aware ETA and delay metadata for dispatch/tracking using
        authoritative UTC time and FallbackETAService when traffic data is unavailable.
        """
        resolved_corr = correlation_id or str(uuid.uuid4())
        eta_res = await self.calculate_eta(
            technician_id,
            job_id,
            traffic_model=traffic_model,
            tenant_id=tenant_id,
            correlation_id=resolved_corr,
        )
        eta_status = str(eta_res.get("status") or "").lower()
        if eta_status == "unknown":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=eta_res.get("message") or "Technician GPS location unavailable",
            )
        is_fallback = (
            eta_status == "estimated"
            or eta_res.get("eta_source") == "FallbackETAService"
            or eta_res.get("fallback") is True
        )
        if is_fallback and not allow_fallback:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Traffic ETA provider unavailable: {eta_res.get('fallback_reason', 'maps_unavailable')}",
            )
        return {
            "status": "CALCULATED",
            "eta_source": "FallbackETAService" if is_fallback else "traffic_aware_route",
            "fallback": "FallbackETAService",
            "eta": eta_res.get("eta"),
            "duration_unit": "minutes",
            "duration_minutes": float(eta_res["duration_minutes"]),
            "base_duration_minutes": float(eta_res.get("base_duration_minutes") or eta_res["duration_minutes"]),
            "traffic_delay_seconds": int(eta_res.get("traffic_delay_seconds") or 0),
            "traffic_delay_minutes": float(eta_res.get("traffic_delay_minutes") or 0.0),
            "traffic_aware": False if is_fallback else bool(eta_res.get("traffic_aware", True)),
            "confidence": "LOW" if is_fallback else "HIGH",
            "provider_verified": not is_fallback,
            "traffic_model": eta_res.get("traffic_model") or traffic_model,
            "distance_km": float(eta_res["distance_km"]),
            "calculation_state": "estimated" if is_fallback else "calculated",
            "cached": bool(eta_res.get("route_cached", False)),
            "fallback_used": is_fallback,
            "fallback_reason": eta_res.get("fallback_reason") if is_fallback else None,
            "tenant_id": eta_res.get("tenant_id") or tenant_id,
            "technician_id": str(technician_id),
            "job_id": str(job_id),
            "correlation_id": eta_res.get("correlation_id") or resolved_corr,
        }

    async def propose_optimized_route(
        self,
        *,
        technician_id: Optional[str] = None,
        job_ids: Optional[List[int]] = None,
        job_id: Optional[int] = None,
        candidate_technician_ids: Optional[List[str | int]] = None,
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        tenant_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Propose an optimized route without mutating authoritative assignments."""
        gmaps = self.maps if isinstance(self.maps, GoogleMapsClient) else GoogleMapsClient(self.redis)
        optimizer = RouteOptimizationService(self.db, self.redis, maps_client=gmaps)
        if technician_id is not None and job_ids is not None:
            return await optimizer.propose_route_for_technician(
                technician_id=technician_id,
                job_ids=job_ids,
                traffic_model=traffic_model,
                allow_fallback=allow_fallback,
                tenant_id=tenant_id,
                correlation_id=correlation_id,
            )
        if job_id is not None:
            return await optimizer.propose_technician_route_for_job(
                job_id=job_id,
                candidate_technician_ids=candidate_technician_ids,
                traffic_model=traffic_model,
                allow_fallback=allow_fallback,
                tenant_id=tenant_id,
                correlation_id=correlation_id,
            )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide (technician_id, job_ids) or job_id for route optimization.",
        )

    async def get_technician_route_display(
        self,
        *,
        technician_id: str,
        job_id: Optional[int] = None,
        allow_fallback: bool = True,
        traffic_model: str = "best_guess",
        tenant_id: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_role: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Build an authorized, frontend-consumable route/distance/ETA display payload
        for a technician and job, explicitly surfacing degraded/fallback state rather than
        returning fake precision on GPS or provider failures.
        """
        resolved_corr = correlation_id or str(uuid.uuid4())
        role_norm = str(actor_role or "dispatcher").strip().lower()
        allowed_roles = {"super_admin", "admin", "head", "dispatcher", "technician", "customer"}
        if role_norm not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")

        tech = self.db.query(models.Technician).filter(
            models.Technician.tech_id == str(technician_id)
        ).first()
        if tech is None:
            try:
                tech = self.db.query(models.Technician).filter(
                    models.Technician.technician_id == int(technician_id)
                ).first()
            except (TypeError, ValueError):
                pass
        if tech is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Technician not found")

        if tenant_id is not None and str(tech.tenant_id) != str(tenant_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant mismatch or access denied")

        if role_norm == "technician" and actor_user_id is not None:
            if str(actor_user_id) not in {str(tech.tech_id), str(tech.technician_id)}:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Technicians can only view their own route display",
                )

        # Resolve active job if not supplied
        job = None
        if job_id is not None:
            job = self.db.query(models.Job).filter(models.Job.id == int(job_id)).first()
            if job is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
            if str(job.tenant_id) != str(tech.tenant_id):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant mismatch or access denied")
        else:
            active_statuses = ["EN_ROUTE", "ON_SITE", "IN_PROGRESS", "ASSIGNED", "ACCEPTED"]
            job = (
                self.db.query(models.Job)
                .filter(
                    models.Job.tenant_id == tech.tenant_id,
                    models.Job.assigned_technician_id == tech.technician_id,
                    models.Job.status.in_(active_statuses),
                )
                .order_by(models.Job.id.desc())
                .first()
            )

        if role_norm == "customer":
            if job is None or actor_user_id is None or str(getattr(job, "customer_id", "")) != str(actor_user_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Customer not authorized for this technician route",
                )
            if job.assigned_technician_id != tech.technician_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Technician is not assigned to this customer job",
                )

        now_utc = datetime.now(timezone.utc)
        gps_keys = [k for k in (tech.tech_id, str(tech.technician_id)) if k]
        latest_gps = None
        for gkey in gps_keys:
            latest_gps = (
                self.db.query(models.GPSPing)
                .filter(models.GPSPing.technician_id == gkey)
                .order_by(models.GPSPing.timestamp.desc())
                .first()
            )
            if latest_gps is not None:
                break

        current_location = None
        gps_stale = True
        if latest_gps is not None and latest_gps.timestamp is not None:
            ping_time = (
                latest_gps.timestamp.replace(tzinfo=timezone.utc)
                if latest_gps.timestamp.tzinfo is None
                else latest_gps.timestamp.astimezone(timezone.utc)
            )
            age_seconds = (now_utc - ping_time).total_seconds()
            gps_stale = age_seconds < 0 or age_seconds > 300
            current_location = {
                "latitude": float(latest_gps.latitude),
                "longitude": float(latest_gps.longitude),
                "last_ping": ping_time.isoformat().replace("+00:00", "Z"),
                "stale": gps_stale,
            }
        elif tech.latitude is not None and tech.longitude is not None:
            current_location = {
                "latitude": float(tech.latitude),
                "longitude": float(tech.longitude),
                "last_ping": tech.last_ping.isoformat().replace("+00:00", "Z") if tech.last_ping else None,
                "stale": False,
            }
            gps_stale = False

        job_site_payload = None
        if job is not None:
            job_site_payload = {
                "job_id": int(job.id),
                "latitude": job.site_latitude,
                "longitude": job.site_longitude,
                "address": job.site_address or job.location,
                "job_status": job.status,
            }

        def _record_display_metrics(degraded_flag: bool) -> None:
            if not self.redis:
                return
            try:
                self.redis.incr("metrics:route_display_requests_total")
                if degraded_flag:
                    self.redis.incr("metrics:route_display_degraded_total")
            except Exception:
                pass

        if job is None:
            _record_display_metrics(False)
            return {
                **get_technician_route_display_status(),
                "technician_id": str(tech.tech_id or tech.technician_id),
                "job_id": None,
                "current_location": current_location,
                "job_site": None,
                "eta": None,
                "route_status": {
                    "state": "NO_ACTIVE_JOB",
                    "precision": "none",
                    "degraded": False,
                    "fallback_used": False,
                    "fallback_reason": None,
                    "eta_source": None,
                    "distance_km": None,
                    "duration_minutes": None,
                    "traffic_delay_minutes": None,
                },
                "tenant_id": str(tech.tenant_id),
                "entity_id": str(tech.tech_id or tech.technician_id),
                "correlation_id": resolved_corr,
            }

        # Validate job site coordinates safely without returning fake route precision
        try:
            validate_coordinates(job.site_latitude, job.site_longitude)
        except GoogleMapsAPIException:
            _record_display_metrics(True)
            return {
                **get_technician_route_display_status(),
                "technician_id": str(tech.tech_id or tech.technician_id),
                "job_id": int(job.id),
                "current_location": current_location,
                "job_site": job_site_payload,
                "eta": None,
                "route_status": {
                    "state": "JOB_COORDINATES_UNAVAILABLE",
                    "precision": "unavailable",
                    "degraded": True,
                    "fallback_used": False,
                    "fallback_reason": "invalid_or_missing_job_coordinates",
                    "eta_source": None,
                    "distance_km": None,
                    "duration_minutes": None,
                    "traffic_delay_minutes": None,
                },
                "tenant_id": str(tech.tenant_id),
                "entity_id": str(job.id),
                "correlation_id": resolved_corr,
            }

        if latest_gps is None or gps_stale:
            degraded_reason = "gps_stale" if latest_gps is not None else "gps_unavailable"
            state_label = "GPS_STALE" if latest_gps is not None else "LOCATION_UNAVAILABLE"
            _record_display_metrics(True)
            return {
                **get_technician_route_display_status(),
                "technician_id": str(tech.tech_id or tech.technician_id),
                "job_id": int(job.id),
                "current_location": current_location,
                "job_site": job_site_payload,
                "eta": None,
                "route_status": {
                    "state": state_label,
                    "precision": "unavailable",
                    "degraded": True,
                    "fallback_used": False,
                    "fallback_reason": degraded_reason,
                    "eta_source": None,
                    "distance_km": None,
                    "duration_minutes": None,
                    "traffic_delay_minutes": None,
                },
                "tenant_id": str(tech.tenant_id),
                "entity_id": str(job.id),
                "correlation_id": resolved_corr,
            }

        eta_res = await self.calculate_traffic_based_eta(
            technician_id=str(tech.tech_id or tech.technician_id),
            job_id=int(job.id),
            traffic_model=traffic_model,
            tenant_id=str(tech.tenant_id),
            allow_fallback=allow_fallback,
            correlation_id=resolved_corr,
        )
        is_fallback = bool(eta_res.get("fallback_used", False))
        _record_display_metrics(is_fallback)
        return {
            **get_technician_route_display_status(),
            "technician_id": str(tech.tech_id or tech.technician_id),
            "job_id": int(job.id),
            "current_location": current_location,
            "job_site": job_site_payload,
            "eta": {
                "timestamp": eta_res.get("eta"),
                "duration_minutes": eta_res.get("duration_minutes"),
                "duration_unit": eta_res.get("duration_unit", "minutes"),
                "traffic_delay_minutes": eta_res.get("traffic_delay_minutes"),
                "distance_km": eta_res.get("distance_km"),
                "traffic_model": eta_res.get("traffic_model"),
            },
            "route_status": {
                "state": "DEGRADED_FALLBACK" if is_fallback else "ON_TRACK",
                "precision": "estimated_haversine" if is_fallback else "traffic_aware",
                "degraded": is_fallback,
                "fallback_used": is_fallback,
                "fallback_reason": eta_res.get("fallback_reason"),
                "eta_source": eta_res.get("eta_source"),
                "distance_km": eta_res.get("distance_km"),
                "duration_minutes": eta_res.get("duration_minutes"),
                "traffic_delay_minutes": eta_res.get("traffic_delay_minutes"),
                "cached": bool(eta_res.get("cached", False)),
            },
            "tenant_id": str(tech.tenant_id),
            "entity_id": str(job.id),
            "correlation_id": eta_res.get("correlation_id") or resolved_corr,
        }


class RouteOptimizationService:
    """
    Domain-layer route selection and stop ordering service.
    Uses DistanceScoringService and GoogleMapsClient strictly as map-signal providers
    while keeping availability, assignment, SLA, and emergency rules in FieldOps.
    Never mutates Job or Technician rows.
    """

    TERMINAL_JOB_STATUSES = frozenset({"COMPLETED", "CLOSED", "CANCELLED", "CANCELED"})
    AVAILABLE_DISPATCH_STATUSES = frozenset({"AVAILABLE", "ONLINE"})
    ACTIVE_ROUTE_STATUSES = frozenset({"AVAILABLE", "ONLINE", "ASSIGNED", "ACTIVE", "EN_ROUTE"})
    UNAVAILABLE_STATUSES = frozenset({"OFFLINE", "UNAVAILABLE", "INACTIVE", "DEACTIVATED", "BREAK"})
    PRIORITY_WEIGHTS = {
        "EMERGENCY": 0,
        "CRITICAL": 0,
        "HIGH": 1,
        "MEDIUM": 2,
        "NORMAL": 2,
        "LOW": 3,
    }

    def __init__(
        self,
        db,
        redis_client,
        maps_client: Optional[GoogleMapsClient] = None,
        distance_service: Optional[DistanceScoringService] = None,
    ):
        self.db = db
        self.redis = redis_client
        self.maps = maps_client if maps_client is not None else GoogleMapsClient(redis_client)
        self.distance_service = distance_service if distance_service is not None else DistanceScoringService()

    def _resolve_technician(self, tech_identifier: str | int) -> Optional[models.Technician]:
        tech = self.db.query(models.Technician).filter(
            models.Technician.tech_id == str(tech_identifier)
        ).first()
        if tech is None:
            try:
                numeric_id = int(tech_identifier)
                tech = self.db.query(models.Technician).filter(
                    models.Technician.technician_id == numeric_id
                ).first()
            except (TypeError, ValueError):
                pass
        return tech

    def _resolve_technician_coords(
        self,
        tech: models.Technician,
        now_utc: datetime,
    ) -> Optional[tuple[float, float]]:
        keys = [k for k in (tech.tech_id, str(tech.technician_id)) if k]
        for key in keys:
            latest_gps = (
                self.db.query(models.GPSPing)
                .filter(models.GPSPing.technician_id == key)
                .order_by(models.GPSPing.timestamp.desc())
                .first()
            )
            if latest_gps is not None and latest_gps.timestamp is not None:
                ping_time = (
                    latest_gps.timestamp.replace(tzinfo=timezone.utc)
                    if latest_gps.timestamp.tzinfo is None
                    else latest_gps.timestamp.astimezone(timezone.utc)
                )
                age = (now_utc - ping_time).total_seconds()
                if 0 <= age <= 300:
                    try:
                        return validate_coordinates(latest_gps.latitude, latest_gps.longitude)
                    except GoogleMapsAPIException:
                        pass

        if tech.latitude is not None and tech.longitude is not None:
            try:
                return validate_coordinates(tech.latitude, tech.longitude)
            except GoogleMapsAPIException:
                return None
        return None

    @classmethod
    def _sla_sort_fields(cls, job: models.Job, now_utc: datetime) -> tuple[int, float, int, bool, bool]:
        priority_upper = str(getattr(job, "priority", "") or "MEDIUM").strip().upper()
        is_emergency = priority_upper in {"EMERGENCY", "CRITICAL"}
        priority_rank = cls.PRIORITY_WEIGHTS.get(priority_upper, 2)

        sla_dl = getattr(job, "sla_deadline", None)
        if sla_dl is not None:
            sla_aware = (
                sla_dl.replace(tzinfo=timezone.utc)
                if sla_dl.tzinfo is None
                else sla_dl.astimezone(timezone.utc)
            )
            remaining_sec = (sla_aware - now_utc).total_seconds()
            sla_breached = remaining_sec <= 0
            if sla_breached:
                sla_bucket = 0
            elif remaining_sec <= 7200:
                sla_bucket = 1
            else:
                sla_bucket = 2
            sla_epoch = sla_aware.timestamp()
        else:
            sla_breached = False
            sla_bucket = 3
            sla_epoch = float("inf")

        # Emergency stops lead tier 0, urgent/breached SLA next, then remaining SLA & priority.
        tier = 0 if is_emergency else (1 if sla_bucket <= 1 else (2 if sla_bucket == 2 else 3))
        return tier, sla_epoch, priority_rank, is_emergency, sla_breached

    def _record_optimization_metric(self, mode: str, fallback_used: bool) -> None:
        if not self.redis:
            return
        try:
            self.redis.incr(f"metrics:route_optimization_total:{mode}")
            if fallback_used:
                self.redis.incr("metrics:route_optimization_fallback_total")
        except Exception:
            pass

    async def propose_route_for_technician(
        self,
        *,
        technician_id: str | int,
        job_ids: List[int],
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        tenant_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Deterministically order a technician's stops using authoritative job/SLA/emergency
        rules and map distance/travel-time signals, returning a non-mutating proposal.
        """
        try:
            normalized_model = validate_traffic_model(traffic_model)
        except GoogleMapsAPIException as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message) from exc

        if not job_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="At least one job_id is required for route optimization.",
            )

        resolved_corr = correlation_id or str(uuid.uuid4())
        tech = self._resolve_technician(technician_id)
        if not tech:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Technician not found: {technician_id}",
            )

        if tenant_id is not None and str(tech.tenant_id) != str(tenant_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tenant mismatch or access denied",
            )

        now_utc = datetime.now(timezone.utc)
        tech_coords = self._resolve_technician_coords(tech, now_utc)
        if tech_coords is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Technician location coordinates unavailable.",
            )

        unique_job_ids = list(dict.fromkeys(int(jid) for jid in job_ids))
        jobs_by_id: dict[int, models.Job] = {}
        for jid in unique_job_ids:
            job = self.db.query(models.Job).filter(models.Job.id == jid).first()
            if not job:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Job not found: {jid}",
                )
            if str(job.tenant_id) != str(tech.tenant_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Tenant mismatch or access denied",
                )
            jobs_by_id[jid] = job

        tech_status_norm = str(getattr(tech, "technician_status", "") or "").strip().upper()
        current_jobs = max(0, int(getattr(tech, "current_jobs", 0) or 0))
        max_jobs = min(max(1, int(getattr(tech, "max_jobs", 5) or 5)), 5)
        remaining_capacity = max(0, max_jobs - current_jobs)

        eligible_jobs: list[models.Job] = []
        excluded_jobs: list[dict[str, Any]] = []
        new_unassigned_allocated = 0

        for jid in sorted(unique_job_ids):
            job = jobs_by_id[jid]
            job_status = str(getattr(job, "status", "") or "").strip().upper()
            if job_status in self.TERMINAL_JOB_STATUSES:
                excluded_jobs.append({"job_id": jid, "reason": "terminal_job_status"})
                continue

            if job.assigned_technician_id is not None and int(job.assigned_technician_id) != int(tech.technician_id):
                excluded_jobs.append({"job_id": jid, "reason": "assigned_to_other_technician"})
                continue

            is_already_assigned_to_tech = (
                job.assigned_technician_id is not None
                and int(job.assigned_technician_id) == int(tech.technician_id)
            )

            if tech_status_norm in self.UNAVAILABLE_STATUSES or (
                not is_already_assigned_to_tech and tech_status_norm not in self.ACTIVE_ROUTE_STATUSES
            ):
                excluded_jobs.append({"job_id": jid, "reason": "technician_unavailable"})
                continue

            if not is_already_assigned_to_tech:
                if new_unassigned_allocated >= remaining_capacity:
                    excluded_jobs.append({"job_id": jid, "reason": "at_max_capacity"})
                    continue
                new_unassigned_allocated += 1

            try:
                validate_coordinates(job.site_latitude, job.site_longitude)
            except GoogleMapsAPIException:
                excluded_jobs.append({"job_id": jid, "reason": "missing_or_invalid_job_coordinates"})
                continue

            eligible_jobs.append(job)

        ordered_stops: list[dict[str, Any]] = []
        fallback_used = False
        fallback_reasons: set[str] = set()
        total_distance_km = 0.0
        total_duration_minutes = 0.0
        cur_lat, cur_lng = tech_coords
        remaining = list(eligible_jobs)
        stop_order = 1

        while remaining:
            stop_inputs = [
                {
                    "stop_id": str(j.id),
                    "lat": float(j.site_latitude),
                    "lng": float(j.site_longitude),
                }
                for j in remaining
            ]
            signals = await self.distance_service.calculate_route_signals(
                (cur_lat, cur_lng),
                stop_inputs,
                self.redis,
                traffic_model=normalized_model,
                allow_fallback=allow_fallback,
                tenant_id=str(tech.tenant_id),
                entity_id=str(tech.tech_id or tech.technician_id),
                correlation_id=resolved_corr,
                maps_client=self.maps,
            )
            signals_by_id = {s["stop_id"]: s for s in signals}

            def _stop_rank(candidate_job: models.Job):
                tier, sla_epoch, prio_rank, _, _ = self._sla_sort_fields(candidate_job, now_utc)
                sig = signals_by_id[str(candidate_job.id)]
                return (
                    tier,
                    sla_epoch,
                    prio_rank,
                    float(sig["duration_minutes"]),
                    float(sig["distance_km"]),
                    int(candidate_job.id),
                )

            chosen = min(remaining, key=_stop_rank)
            chosen_sig = signals_by_id[str(chosen.id)]
            tier, _, _, is_emergency, sla_breached = self._sla_sort_fields(chosen, now_utc)

            if chosen_sig.get("fallback_used"):
                fallback_used = True
                if chosen_sig.get("fallback_reason"):
                    fallback_reasons.add(str(chosen_sig["fallback_reason"]))

            total_distance_km = round(total_distance_km + float(chosen_sig["distance_km"]), 2)
            total_duration_minutes = round(total_duration_minutes + float(chosen_sig["duration_minutes"]), 1)

            ordered_stops.append(
                {
                    "sequence": stop_order,
                    "job_id": int(chosen.id),
                    "priority": str(chosen.priority or "MEDIUM").upper(),
                    "is_emergency": is_emergency,
                    "sla_breached": sla_breached,
                    "sla_deadline": chosen.sla_deadline.isoformat() if chosen.sla_deadline else None,
                    "priority_tier": tier,
                    "already_assigned": chosen.assigned_technician_id == tech.technician_id,
                    "leg_distance_km": round(float(chosen_sig["distance_km"]), 2),
                    "leg_duration_minutes": round(float(chosen_sig["duration_minutes"]), 1),
                    "cumulative_distance_km": total_distance_km,
                    "cumulative_duration_minutes": total_duration_minutes,
                    "traffic_delay_minutes": float(chosen_sig["traffic_delay_minutes"]),
                    "signal_source": chosen_sig["source"],
                    "fallback_used": bool(chosen_sig["fallback_used"]),
                }
            )
            cur_lat = float(chosen.site_latitude)
            cur_lng = float(chosen.site_longitude)
            remaining.remove(chosen)
            stop_order += 1

        self._record_optimization_metric("technician_multi_stop", fallback_used)
        return {
            **dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG),
            "mode": "technician_multi_stop",
            "proposed_only": True,
            "mutations_applied": False,
            "technician_id": str(tech.tech_id or tech.technician_id),
            "technician_status": tech.technician_status,
            "current_jobs": current_jobs,
            "max_jobs": max_jobs,
            "total_stops": len(ordered_stops),
            "total_distance_km": total_distance_km,
            "total_duration_minutes": total_duration_minutes,
            "traffic_model": normalized_model,
            "fallback_used": fallback_used,
            "fallback_reasons": sorted(fallback_reasons),
            "optimized_route": ordered_stops,
            "excluded_jobs": excluded_jobs,
            "tenant_id": str(tech.tenant_id),
            "entity_id": str(tech.tech_id or tech.technician_id),
            "correlation_id": resolved_corr,
        }

    async def propose_technician_route_for_job(
        self,
        *,
        job_id: int,
        candidate_technician_ids: Optional[List[str | int]] = None,
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        tenant_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Deterministically rank eligible technicians for a job using authoritative
        availability, capacity, SLA/emergency rules and map distance/travel-time signals.
        """
        try:
            normalized_model = validate_traffic_model(traffic_model)
        except GoogleMapsAPIException as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message) from exc

        resolved_corr = correlation_id or str(uuid.uuid4())
        job = self.db.query(models.Job).filter(models.Job.id == job_id).first()
        if not job:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

        if tenant_id is not None and str(job.tenant_id) != str(tenant_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant mismatch or access denied")

        job_status = str(getattr(job, "status", "") or "").strip().upper()
        if job_status in self.TERMINAL_JOB_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Cannot optimize route for terminal job status: {job.status}",
            )

        try:
            job_lat, job_lng = validate_coordinates(job.site_latitude, job.site_longitude)
        except GoogleMapsAPIException as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message) from exc

        now_utc = datetime.now(timezone.utc)
        tier, _, _, is_emergency, sla_breached = self._sla_sort_fields(job, now_utc)

        excluded_candidates: list[dict[str, Any]] = []
        if candidate_technician_ids is not None:
            candidates = []
            seen_pks: set[int] = set()
            for cand_id in candidate_technician_ids:
                tech = self._resolve_technician(cand_id)
                if not tech:
                    excluded_candidates.append({"technician_id": str(cand_id), "reason": "not_found"})
                    continue
                if str(tech.tenant_id) != str(job.tenant_id):
                    excluded_candidates.append({"technician_id": str(cand_id), "reason": "tenant_mismatch"})
                    continue
                if tech.technician_id not in seen_pks:
                    seen_pks.add(tech.technician_id)
                    candidates.append(tech)
        else:
            candidates = (
                self.db.query(models.Technician)
                .filter(models.Technician.tenant_id == job.tenant_id)
                .order_by(models.Technician.technician_id.asc())
                .all()
            )

        eligible_techs: list[tuple[models.Technician, tuple[float, float]]] = []
        for tech in candidates:
            cand_key = str(tech.tech_id or tech.technician_id)
            tech_status_norm = str(getattr(tech, "technician_status", "") or "").strip().upper()
            is_assigned_here = (
                job.assigned_technician_id is not None
                and int(job.assigned_technician_id) == int(tech.technician_id)
            )
            current_jobs = max(0, int(getattr(tech, "current_jobs", 0) or 0))
            max_jobs = min(max(1, int(getattr(tech, "max_jobs", 5) or 5)), 5)

            if is_assigned_here:
                if tech_status_norm in {"OFFLINE", "DEACTIVATED"}:
                    excluded_candidates.append({"technician_id": cand_key, "reason": "technician_offline"})
                    continue
            else:
                if tech_status_norm not in self.AVAILABLE_DISPATCH_STATUSES:
                    excluded_candidates.append({"technician_id": cand_key, "reason": "not_available"})
                    continue
                if current_jobs >= max_jobs:
                    excluded_candidates.append({"technician_id": cand_key, "reason": "workload_limit_reached"})
                    continue

            coords = self._resolve_technician_coords(tech, now_utc)
            if coords is None:
                excluded_candidates.append({"technician_id": cand_key, "reason": "missing_or_invalid_coordinates"})
                continue

            eligible_techs.append((tech, coords))

        fallback_used = False
        fallback_reasons: set[str] = set()
        ranked_route: list[dict[str, Any]] = []

        if eligible_techs:
            stops = [
                {
                    "stop_id": str(t.tech_id or t.technician_id),
                    "lat": c[0],
                    "lng": c[1],
                }
                for t, c in eligible_techs
            ]
            signals = await self.distance_service.calculate_route_signals(
                (job_lat, job_lng),
                stops,
                self.redis,
                traffic_model=normalized_model,
                allow_fallback=allow_fallback,
                reverse_direction=True,
                tenant_id=str(job.tenant_id),
                entity_id=str(job.id),
                correlation_id=resolved_corr,
                maps_client=self.maps,
            )
            signals_by_id = {s["stop_id"]: s for s in signals}

            for tech, _coords in eligible_techs:
                cand_key = str(tech.tech_id or tech.technician_id)
                sig = signals_by_id[cand_key]
                is_assigned_here = (
                    job.assigned_technician_id is not None
                    and int(job.assigned_technician_id) == int(tech.technician_id)
                )
                if sig.get("fallback_used"):
                    fallback_used = True
                    if sig.get("fallback_reason"):
                        fallback_reasons.add(str(sig["fallback_reason"]))
                ranked_route.append(
                    {
                        "technician_id": cand_key,
                        "technician_pk": int(tech.technician_id),
                        "technician_status": tech.technician_status,
                        "current_jobs": max(0, int(getattr(tech, "current_jobs", 0) or 0)),
                        "max_jobs": min(max(1, int(getattr(tech, "max_jobs", 5) or 5)), 5),
                        "already_assigned_to_job": is_assigned_here,
                        "distance_km": round(float(sig["distance_km"]), 2),
                        "duration_minutes": round(float(sig["duration_minutes"]), 1),
                        "traffic_delay_minutes": float(sig["traffic_delay_minutes"]),
                        "distance_score": float(sig["distance_score"]),
                        "signal_source": sig["source"],
                        "fallback_used": bool(sig["fallback_used"]),
                    }
                )

            ranked_route.sort(
                key=lambda item: (
                    0 if item["already_assigned_to_job"] else 1,
                    float(item["duration_minutes"]),
                    float(item["distance_km"]),
                    int(item["current_jobs"]),
                    str(item["technician_id"]),
                )
            )
            for idx, item in enumerate(ranked_route, start=1):
                item["rank"] = idx

        self._record_optimization_metric("job_dispatch_selection", fallback_used)
        return {
            **dict(DEFAULT_ROUTE_OPTIMIZATION_CONFIG),
            "mode": "job_dispatch_selection",
            "proposed_only": True,
            "mutations_applied": False,
            "job_id": int(job.id),
            "priority": str(job.priority or "MEDIUM").upper(),
            "is_emergency": is_emergency,
            "sla_breached": sla_breached,
            "sla_deadline": job.sla_deadline.isoformat() if job.sla_deadline else None,
            "priority_tier": tier,
            "already_assigned": job.assigned_technician_id is not None,
            "assigned_technician_id": job.assigned_technician_id,
            "recommended_technician": ranked_route[0] if ranked_route else None,
            "optimized_route": ranked_route,
            "excluded_candidates": excluded_candidates,
            "traffic_model": normalized_model,
            "fallback_used": fallback_used,
            "fallback_reasons": sorted(fallback_reasons),
            "tenant_id": str(job.tenant_id),
            "entity_id": str(job.id),
            "correlation_id": resolved_corr,
        }

    @staticmethod
    def _resolve_fixed_appointment(
        job: models.Job,
        fixed_overrides: Optional[dict[int, datetime]] = None,
    ) -> Optional[datetime]:
        """Resolve an authoritative fixed appointment timestamp for a job when present."""
        if fixed_overrides and int(job.id) in fixed_overrides:
            appt = fixed_overrides[int(job.id)]
            return appt.replace(tzinfo=timezone.utc) if appt.tzinfo is None else appt.astimezone(timezone.utc)
        pref_date = getattr(job, "preferred_service_date", None)
        pref_time = getattr(job, "preferred_service_time", None)
        if pref_date is not None and pref_time is not None:
            return datetime.combine(pref_date, pref_time, tzinfo=timezone.utc)
        return None

    async def plan_multi_job_route(
        self,
        *,
        technician_id: str | int,
        job_ids: List[int],
        fixed_job_appointments: Optional[dict[int, datetime]] = None,
        traffic_model: str = "best_guess",
        allow_fallback: bool = True,
        max_stops: int = 10,
        tenant_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Plan a deterministic multi-job route sequence for one technician using
        authoritative tenant/availability/capacity/appointment/emergency/SLA constraints
        and consecutive map transition signals without mutating database state.
        """
        try:
            normalized_model = validate_traffic_model(traffic_model)
        except GoogleMapsAPIException as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message) from exc

        if not job_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="At least one job_id is required for multi-job route planning.",
            )

        resolved_corr = correlation_id or str(uuid.uuid4())
        tech = self._resolve_technician(technician_id)
        if not tech:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Technician not found: {technician_id}")

        if tenant_id is not None and str(tech.tenant_id) != str(tenant_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant mismatch or access denied")

        now_utc = datetime.now(timezone.utc)
        tech_coords = self._resolve_technician_coords(tech, now_utc)
        if tech_coords is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Technician location coordinates unavailable.",
            )

        unique_job_ids = list(dict.fromkeys(int(jid) for jid in job_ids))
        jobs_by_id: dict[int, models.Job] = {}
        for jid in unique_job_ids:
            job = self.db.query(models.Job).filter(models.Job.id == jid).first()
            if not job:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job not found: {jid}")
            if str(job.tenant_id) != str(tech.tenant_id):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant mismatch or access denied")
            jobs_by_id[jid] = job

        tech_status_norm = str(getattr(tech, "technician_status", "") or "").strip().upper()
        current_jobs = max(0, int(getattr(tech, "current_jobs", 0) or 0))
        max_jobs = min(max(1, int(getattr(tech, "max_jobs", 5) or 5)), 5)
        remaining_capacity = max(0, max_jobs - current_jobs)

        eligible_jobs: list[models.Job] = []
        excluded_jobs: list[dict[str, Any]] = []
        new_unassigned_allocated = 0

        for jid in sorted(unique_job_ids):
            job = jobs_by_id[jid]
            job_status = str(getattr(job, "status", "") or "").strip().upper()
            if job_status in self.TERMINAL_JOB_STATUSES:
                excluded_jobs.append({"job_id": jid, "reason": "terminal_job_status"})
                continue
            if job.assigned_technician_id is not None and int(job.assigned_technician_id) != int(tech.technician_id):
                excluded_jobs.append({"job_id": jid, "reason": "assigned_to_other_technician"})
                continue

            is_assigned_to_tech = (
                job.assigned_technician_id is not None
                and int(job.assigned_technician_id) == int(tech.technician_id)
            )
            if tech_status_norm in self.UNAVAILABLE_STATUSES or (
                not is_assigned_to_tech and tech_status_norm not in self.ACTIVE_ROUTE_STATUSES
            ):
                excluded_jobs.append({"job_id": jid, "reason": "technician_unavailable"})
                continue
            if not is_assigned_to_tech:
                if new_unassigned_allocated >= remaining_capacity:
                    excluded_jobs.append({"job_id": jid, "reason": "at_max_capacity"})
                    continue
                new_unassigned_allocated += 1

            try:
                validate_coordinates(job.site_latitude, job.site_longitude)
            except GoogleMapsAPIException:
                excluded_jobs.append({"job_id": jid, "reason": "missing_or_invalid_job_coordinates"})
                continue

            if len(eligible_jobs) >= max(1, int(max_stops)):
                excluded_jobs.append({"job_id": jid, "reason": "max_stops_limit_reached"})
                continue

            eligible_jobs.append(job)

        ordered_sequence: list[dict[str, Any]] = []
        fallback_used = False
        fallback_reasons: set[str] = set()
        total_distance_km = 0.0
        total_duration_minutes = 0.0
        cur_lat, cur_lng = tech_coords
        prev_label = "technician_origin"
        remaining = list(eligible_jobs)
        seq = 1
        emergency_count = 0
        fixed_appt_count = 0
        sla_breached_count = 0

        while remaining:
            stop_inputs = [
                {
                    "stop_id": str(j.id),
                    "lat": float(j.site_latitude),
                    "lng": float(j.site_longitude),
                }
                for j in remaining
            ]
            signals = await self.distance_service.calculate_route_signals(
                (cur_lat, cur_lng),
                stop_inputs,
                self.redis,
                traffic_model=normalized_model,
                allow_fallback=allow_fallback,
                tenant_id=str(tech.tenant_id),
                entity_id=str(tech.tech_id or tech.technician_id),
                correlation_id=resolved_corr,
                maps_client=self.maps,
            )
            signals_by_id = {s["stop_id"]: s for s in signals}

            def _multi_job_key(cand: models.Job):
                base_tier, sla_epoch, prio_rank, is_emg, _ = self._sla_sort_fields(cand, now_utc)
                appt_dt = self._resolve_fixed_appointment(cand, fixed_job_appointments)
                is_fixed = appt_dt is not None
                # Precedence: Tier 0 Emergency -> Tier 1 Fixed Appointment -> Tier 2 Breached/Urgent SLA -> Tier 3 Normal
                if is_emg:
                    effective_tier = 0
                    constraint_ts = sla_epoch
                elif is_fixed:
                    effective_tier = 1
                    constraint_ts = appt_dt.timestamp()
                elif base_tier <= 1:
                    effective_tier = 2
                    constraint_ts = sla_epoch
                else:
                    effective_tier = 3
                    constraint_ts = sla_epoch

                sig = signals_by_id[str(cand.id)]
                return (
                    effective_tier,
                    constraint_ts,
                    prio_rank,
                    float(sig["duration_minutes"]),
                    float(sig["distance_km"]),
                    int(cand.id),
                )

            chosen = min(remaining, key=_multi_job_key)
            chosen_sig = signals_by_id[str(chosen.id)]
            base_tier, _, _, is_emg, sla_breached = self._sla_sort_fields(chosen, now_utc)
            appt_dt = self._resolve_fixed_appointment(chosen, fixed_job_appointments)
            is_fixed = appt_dt is not None

            if chosen_sig.get("fallback_used"):
                fallback_used = True
                if chosen_sig.get("fallback_reason"):
                    fallback_reasons.add(str(chosen_sig["fallback_reason"]))

            leg_dist_km = round(float(chosen_sig["distance_km"]), 2)
            leg_dur_min = round(float(chosen_sig["duration_minutes"]), 1)
            total_distance_km = round(total_distance_km + leg_dist_km, 2)
            total_duration_minutes = round(total_duration_minutes + leg_dur_min, 1)
            eta_dt = now_utc + timedelta(minutes=total_duration_minutes)

            sla_aware = None
            if chosen.sla_deadline is not None:
                sla_aware = (
                    chosen.sla_deadline.replace(tzinfo=timezone.utc)
                    if chosen.sla_deadline.tzinfo is None
                    else chosen.sla_deadline.astimezone(timezone.utc)
                )
            sla_at_risk = bool(sla_aware is not None and eta_dt > sla_aware)

            if is_emg:
                emergency_count += 1
                eff_tier = 0
                rationale_text = "Emergency priority dispatch"
            elif is_fixed:
                fixed_appt_count += 1
                eff_tier = 1
                rationale_text = f"Fixed appointment @ {appt_dt.isoformat().replace('+00:00', 'Z')}"
            elif base_tier <= 1:
                eff_tier = 2
                rationale_text = "Urgent SLA deadline precedence"
            else:
                eff_tier = 3
                rationale_text = "Shortest consecutive transition"

            if sla_breached:
                sla_breached_count += 1

            ordered_sequence.append(
                {
                    "sequence": seq,
                    "job_id": int(chosen.id),
                    "priority": str(chosen.priority or "MEDIUM").upper(),
                    "is_emergency": is_emg,
                    "is_fixed_appointment": is_fixed,
                    "appointment_time": appt_dt.isoformat().replace("+00:00", "Z") if appt_dt else None,
                    "sla_deadline": chosen.sla_deadline.isoformat() if chosen.sla_deadline else None,
                    "sla_breached": sla_breached,
                    "sla_at_risk_after_arrival": sla_at_risk,
                    "priority_tier": eff_tier,
                    "already_assigned": chosen.assigned_technician_id == tech.technician_id,
                    "transition_from": prev_label,
                    "transition_distance_km": leg_dist_km,
                    "transition_duration_minutes": leg_dur_min,
                    "cumulative_distance_km": total_distance_km,
                    "cumulative_duration_minutes": total_duration_minutes,
                    "estimated_arrival": eta_dt.isoformat().replace("+00:00", "Z"),
                    "traffic_delay_minutes": float(chosen_sig["traffic_delay_minutes"]),
                    "selection_rationale": rationale_text,
                    "signal_source": chosen_sig["source"],
                    "fallback_used": bool(chosen_sig["fallback_used"]),
                }
            )
            cur_lat = float(chosen.site_latitude)
            cur_lng = float(chosen.site_longitude)
            prev_label = f"job:{chosen.id}"
            remaining.remove(chosen)
            seq += 1

        if self.redis:
            try:
                self.redis.incr("metrics:multi_job_planning_total")
                if fallback_used:
                    self.redis.incr("metrics:multi_job_planning_fallback_total")
            except Exception:
                pass

        return {
            **dict(DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG),
            "proposed_only": True,
            "mutations_applied": False,
            "technician_id": str(tech.tech_id or tech.technician_id),
            "technician_status": tech.technician_status,
            "total_eligible_jobs": len(ordered_sequence),
            "total_distance_km": total_distance_km,
            "total_duration_minutes": total_duration_minutes,
            "traffic_model": normalized_model,
            "fallback_used": fallback_used,
            "fallback_reasons": sorted(fallback_reasons),
            "ordered_job_sequence": ordered_sequence,
            "excluded_jobs": excluded_jobs,
            "rationale": {
                "ordering_policy": "emergency > fixed_appointment > urgent_sla > consecutive_transition",
                "emergency_jobs_scheduled": emergency_count,
                "fixed_appointments_scheduled": fixed_appt_count,
                "sla_breached_jobs_scheduled": sla_breached_count,
                "transitions_computed": len(ordered_sequence),
                "signal_precision": "fallback_estimated" if fallback_used else "traffic_aware",
            },
            "tenant_id": str(tech.tenant_id),
            "entity_id": str(tech.tech_id or tech.technician_id),
            "correlation_id": resolved_corr,
        }

# ---------------------------------------------------------------------------
# GPS Processing Queue Management (Story: Create GPS processing queue)
# ---------------------------------------------------------------------------

from app.celery_app import (
    GPS_QUEUE,
    GPS_ROUTING_KEY,
    get_gps_processing_queue_config,
    create_gps_processing_queue,
    CreateGPSProcessingQueue,
    Create_gps_processing_queue,
)

