import json
import uuid
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, List, Optional
from fastapi import HTTPException, status

from .. import models
from ..services.ola_map_client import OlaMapsClient, MapsAPIException
from .google_maps_client import (
    DEFAULT_TRAFFIC_ETA_CONFIG,
    DEFAULT_TRAVEL_TIME_CONFIG,
    VALID_TRAFFIC_MODELS,
    GoogleMapsClient,
    MapsAPIException as GoogleMapsAPIException,
    AddTrafficBasedETA,
    Add_traffic_based_eta,
    CalculateTravelTime,
    Calculate_travel_time,
    add_traffic_based_eta,
    calculate_travel_time,
    get_traffic_eta_config,
    get_traffic_eta_status,
    get_travel_time_config,
    get_travel_time_status,
    validate_coordinates,
    validate_traffic_model,
)
from .fallback_eta_service import FallbackETAService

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
            "traffic_aware": bool(route.get("traffic_aware", True)),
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
            "traffic_aware": bool(eta_res.get("traffic_aware", not is_fallback)),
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

