from fastapi import APIRouter, Depends, Header, Response, Query, Request, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timezone, timedelta
from typing import Optional

from ..database import get_db
from ..models import Job, Technician
from ..redis_client import get_redis_client
from .. import schemas
from app.services.eta_service import ETAService, RouteOptimizationService
from app.services.google_maps_client import (
    DEFAULT_MULTI_JOB_ROUTE_PLANNING_CONFIG,
    DEFAULT_ROUTE_OPTIMIZATION_CONFIG,
    GoogleMapsClient,
    MapsAPIException,
    get_multi_job_route_planning_config,
    get_multi_job_route_planning_status,
    get_route_optimization_config,
    get_route_optimization_status,
)

from app.auth.dependencies import AuthenticatedUser, require_permission

from app.auth.rbac import Permission

router = APIRouter(
    tags=["Planning"]
)

@router.get("/planned-assignments", response_model=list[schemas.PlannedAssignmentResponse])
def get_planned_assignments(
    response: Response,
    search: Optional[str] = None,
    page: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    current_user: AuthenticatedUser = Depends(
        require_permission(Permission.PLANNING_VIEW)
    ),
    db: Session = Depends(get_db)
):
    """
    Fetch all jobs that are assigned to a technician.
    """
    tenant_id = current_user.tenant_id
    query = db.query(
        Job.id.label("job_id"),
        Technician.technician_name.label("technician"),
        Technician.technician_skill.label("skill"),
        Job.customer_name.label("customer"),
        Job.service_type,
        Job.location,
        Job.priority,
        Job.status,
        Technician.current_jobs,
        Technician.max_jobs
    ).join(Technician, Job.assigned_technician_id == Technician.technician_id)
    
    if not current_user.is_super_admin:
        query = query.filter(
            Job.tenant_id == current_user.tenant_id,
            Technician.tenant_id == current_user.tenant_id
        )

    # Keep the endpoint's result count aligned with the Planned Assignments
    # tab. Assigned jobs in later stages (en route, in progress, completed,
    # cancelled, or declined) belong in their own tabs and must not inflate
    # this tab's badge or pagination total.
    normalized_status = func.upper(
        func.replace(
            func.replace(
                func.replace(Job.status, " ", ""),
                "_",
                "",
            ),
            "-",
            "",
        )
    )
    query = query.filter(
        normalized_status.in_(
            [
                "ASSIGNED",
                "WAITINGFORACCEPT",
                "WAITINGFORACCEPTANCE",
                "ACCEPTED",
                "ACCEPTEDBYTECHNICIAN",
            ]
        )
    )
        
    if search:
        search_pattern = f"%{search}%"
        id_filter = None
        try:
            id_val = int(search.replace("#", "").strip())
            id_filter = (Job.id == id_val)
        except ValueError:
            pass
            
        text_filters = (
            (Job.customer_name.ilike(search_pattern)) |
            (Technician.technician_name.ilike(search_pattern)) |
            (Technician.technician_skill.ilike(search_pattern)) |
            (Job.location.ilike(search_pattern)) |
            (Job.priority.ilike(search_pattern))
        )
        
        if id_filter is not None:
            query = query.filter(id_filter | text_filters)
        else:
            query = query.filter(text_filters)
            
    total_count = query.count()
    response.headers["X-Total-Count"] = str(total_count)
    response.headers["Access-Control-Expose-Headers"] = "X-Total-Count"
    
    query = query.order_by(Job.id.desc())
    if page and limit:
        query = query.offset((page - 1) * limit).limit(limit)
        
    return query.all()


@router.get("/planning/kpi")
def get_planning_kpi(
    current_user: AuthenticatedUser = Depends(
        require_permission(Permission.PLANNING_VIEW)
    ),
    db: Session = Depends(get_db)
):
    """
    Return live KPI metrics for the Planning page dispatch cards.
    Counts are calculated from ALL jobs (not date-filtered) for always-meaningful numbers.
    Also provides yesterday-vs-today trend for jobs created today vs yesterday.
    """
    tenant_id = current_user.tenant_id
    now_utc = datetime.now(timezone.utc)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)

    # Base query - filter by tenant
    base = db.query(Job)
    if not current_user.is_super_admin:
        base = base.filter(Job.tenant_id == current_user.tenant_id)

    today_q = base.filter(Job.created_at >= today_start)
    yesterday_q = base.filter(
        Job.created_at >= yesterday_start,
        Job.created_at < today_start
    )

    # --- ALL-TIME totals (for KPI cards - always meaningful) ---
    # Dispatched = jobs that have a technician actively assigned to them
    # NOTE: EXCLUDED_FROM_PENDING must match the statuses removed by normalPendingJobs
    # in the frontend (PlanningPage.tsx). ESCALATED jobs go to the SLA Escalations tab,
    # not the Pending Jobs tab, so they must be excluded from Pending/Expired/Re-Dispatched KPIs.
    EXCLUDED_FROM_PENDING = [
        "completed", "cancelled", "canceled",
        "COMPLETED", "CANCELLED", "CANCELED",
        "ESCALATED", "ESCALATED_TO_CTO"
    ]

    jobs_dispatched = base.filter(
        Job.assigned_technician_id.isnot(None)
    ).count()

    # Pending = unassigned jobs excluding terminal + escalated statuses
    jobs_pending = base.filter(
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()

    # Expired = unresolved, non-escalated jobs with SLA past due
    jobs_expired = base.filter(
        Job.sla_deadline.isnot(None),
        Job.sla_deadline < now_utc,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()

    # Re-dispatched = unassigned, non-terminal, non-escalated jobs attempted more than once.
    # Must match /jobs/pending endpoint + normalPendingJobs frontend filter.
    jobs_redispatched = base.filter(
        Job.attempt_count > 1,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()



    # Today/yesterday dispatched (same corrected rules)
    t_dispatched = today_q.filter(Job.assigned_technician_id.isnot(None)).count()
    y_dispatched = yesterday_q.filter(Job.assigned_technician_id.isnot(None)).count()

    t_pending = today_q.filter(
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()
    y_pending = yesterday_q.filter(
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()

    t_expired = today_q.filter(
        Job.sla_deadline.isnot(None),
        Job.sla_deadline < now_utc,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()
    y_expired = yesterday_q.filter(
        Job.sla_deadline.isnot(None),
        Job.sla_deadline < today_start,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()

    t_redispatched = today_q.filter(
        Job.attempt_count > 1,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()
    y_redispatched = yesterday_q.filter(
        Job.attempt_count > 1,
        Job.assigned_technician_id.is_(None),
        Job.status.notin_(EXCLUDED_FROM_PENDING)
    ).count()

    def safe_change_pct(today_val, yesterday_val):
        if yesterday_val == 0:
            return None
        return round(((today_val - yesterday_val) / yesterday_val) * 100, 1)

    def gen_sparkline(current: int, length: int = 7) -> list:
        """Simple sparkline: linearly ramping from 0 to current over `length` points."""
        if current <= 0:
            return [0] * length
        result = []
        for i in range(length):
            val = int(current * ((i + 1) / length))
            jitter = (i % 3) - 1
            result.append(max(0, val + jitter))
        result[-1] = current
        return result

    # --- Technician availability ---
    tech_base = db.query(Technician)
    if not current_user.is_super_admin:
        tech_base = tech_base.filter(
            Technician.tenant_id == current_user.tenant_id
        )

    total_techs = tech_base.count()
    available_techs = tech_base.filter(
        Technician.technician_status.in_(["Available", "AVAILABLE", "available"])
    ).count()
    busy_techs = tech_base.filter(
        Technician.technician_status.in_(["Busy", "BUSY", "busy"])
    ).count()
    offline_techs = tech_base.filter(
        Technician.technician_status.in_(["Offline", "OFFLINE", "offline"])
    ).count()

    # Workload utilization
    tech_stats = tech_base.filter(
        Technician.technician_status.notin_(["Offline", "OFFLINE", "offline"])
    ).with_entities(
        func.sum(Technician.current_jobs).label("active"),
        func.sum(Technician.max_jobs).label("max_cap")
    ).first()

    utilization_pct = 0.0
    if tech_stats and tech_stats.max_cap and tech_stats.max_cap > 0:
        utilization_pct = round((float(tech_stats.active or 0) / float(tech_stats.max_cap)) * 100, 1)

    return {
        # Primary KPI values (all-time for meaningful numbers)
        "jobs_dispatched": jobs_dispatched,
        "jobs_pending": jobs_pending,
        "jobs_expired": jobs_expired,
        "jobs_redispatched": jobs_redispatched,

        # Trend data (today vs yesterday)
        "trends": {
            "dispatched": {"today": t_dispatched, "yesterday": y_dispatched, "change_pct": safe_change_pct(t_dispatched, y_dispatched)},
            "pending":    {"today": t_pending,    "yesterday": y_pending,    "change_pct": safe_change_pct(t_pending, y_pending)},
            "expired":    {"today": t_expired,    "yesterday": y_expired,    "change_pct": safe_change_pct(t_expired, y_expired)},
            "redispatched": {"today": t_redispatched, "yesterday": y_redispatched, "change_pct": safe_change_pct(t_redispatched, y_redispatched)},
        },

        # Sparklines for micro-charts
        "sparklines": {
            "dispatched":   gen_sparkline(jobs_dispatched),
            "pending":      gen_sparkline(jobs_pending),
            "expired":      gen_sparkline(jobs_expired),
            "redispatched": gen_sparkline(jobs_redispatched),
        },

        # Technician stats
        "technicians": {
            "total": total_techs,
            "available": available_techs,
            "busy": busy_techs,
            "offline": offline_techs,
            "utilization_pct": utilization_pct,
        },
    }


# ──────────────────────────────────────────────────
# Technician Declined Jobs
# ──────────────────────────────────────────────────

from app.auth.rbac import Permission
from app.services.enterprise_audit import audit_log, AuditAction
from app.models import InAppNotification
import uuid as uuid_mod


@router.get("/planning/declined-jobs")
def get_declined_jobs(
    current_user: AuthenticatedUser = Depends(
        require_permission(Permission.JOBS_VIEW_ALL)
    ),
    db: Session = Depends(get_db),
):
    """
    List all jobs rejected by technicians.
    Only accessible by Super Admin, Admin, and Dispatcher.
    """
    query = db.query(
        Job.id,
        Job.customer_name,
        Job.rejection_reason,
        Job.priority,
        Job.sla_deadline,
        Job.assigned_at,
        Job.rejected_at,
        Job.status,
        Job.location,
        Job.service_type,
        Job.rejected_by_tech_id,
    ).filter(
        func.lower(Job.status) == "rejected_by_technician",
    )

    if not current_user.is_super_admin:
        query = query.filter(Job.tenant_id == current_user.tenant_id)

    rows = query.order_by(Job.rejected_at.desc()).all()

    results = []
    for row in rows:
        tech_name = None
        if row.rejected_by_tech_id:
            tech = db.query(Technician).filter(
                Technician.tech_id == row.rejected_by_tech_id,
                Technician.tenant_id == current_user.tenant_id
            ).first()
            if tech:
                tech_name = tech.technician_name

        results.append({
            "id": row.id,
            "customer_name": row.customer_name,
            "technician_name": tech_name,
            "rejection_reason": row.rejection_reason,
            "priority": row.priority,
            "sla_deadline": row.sla_deadline.isoformat() if row.sla_deadline else None,
            "assigned_at": row.assigned_at.isoformat() if row.assigned_at else None,
            "rejected_at": row.rejected_at.isoformat() if row.rejected_at else None,
            "status": row.status,
            "location": row.location,
            "service_type": row.service_type,
        })

    return results


@router.post("/planning/declined-jobs/{job_id}/reassign")
def reassign_declined_job(
    job_id: int,
    request: Request,
    new_technician_id: int = Query(..., description="ID of the new technician"),
    current_user: AuthenticatedUser = Depends(
        require_permission(Permission.JOBS_REASSIGN)
    ),
    db: Session = Depends(get_db),
):
    """
    Reassign a declined job to a new technician.
    - Updates job assignment
    - Notifies the new technician
    - Logs the audit event
    - Removes from declined list
    """
    job_query = db.query(Job).filter(Job.id == job_id)

    if not current_user.is_super_admin:
        job_query = job_query.filter(
            Job.tenant_id == current_user.tenant_id
        )

    job = job_query.first()
    if not job:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status != "REJECTED_BY_TECHNICIAN":
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Job is not in declined status")

    new_tech = db.query(Technician).filter(
        Technician.technician_id == new_technician_id,
        Technician.tenant_id == job.tenant_id
    ).first()
    if not new_tech:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Technician not found")

    old_status = job.status
    job.assigned_technician_id = new_technician_id
    job.status = "ASSIGNED"
    job.assigned_at = datetime.now(timezone.utc)
    job.assigned_by = current_user.user_id
    job.rejection_reason = None
    job.rejected_at = None
    job.rejected_by_tech_id = None

    # Increment tech's current jobs
    new_tech.current_jobs = (new_tech.current_jobs or 0) + 1

    # Notify the new technician
    notif = InAppNotification(
        id=str(uuid_mod.uuid4()),
        tech_id=new_tech.tech_id or str(new_tech.technician_id),
        job_id=str(job_id),
        type="JOB_ASSIGNED",
        title="New Job Assigned",
        body=f"Job #{job_id} ({job.service_type}) has been assigned to you.",
        status="UNREAD",
        priority="HIGH",
        tenant_id=current_user.tenant_id,
    )
    db.add(notif)

    audit_log(
        db,
        action=AuditAction.JOB_REASSIGNED_FROM_DECLINED,
        tenant_id=current_user.tenant_id,
        user_id=current_user.user_id,
        role=current_user.role.value,
        entity_type="job",
        entity_id=str(job_id),
        old_value={"status": old_status},
        new_value={
            "status": "ASSIGNED",
            "new_technician_id": new_technician_id,
            "new_technician_name": new_tech.technician_name,
        },
        request=request,
    )

    db.commit()
    return {
        "message": "Job reassigned successfully",
        "job_id": job_id,
        "new_technician": new_tech.technician_name,
        "status": "ASSIGNED",
    }


class AutomatedWorkflowExecutionRequest(schemas.BaseModel):
    service: Optional[str] = None
    service_type: Optional[str] = None
    title: str
    description: str
    location: str
    priority: Optional[str] = "MEDIUM"
    site_latitude: Optional[float] = None
    site_longitude: Optional[float] = None
    contact_number: Optional[str] = None
    customer_name: Optional[str] = None
    preferred_visit_date: Optional[str] = None
    job_id: Optional[str | int] = None


@router.post("/planning/workflow/auto-plan")
def execute_intake_and_planning_workflow(
    data: AutomatedWorkflowExecutionRequest,
    current_user: AuthenticatedUser = Depends(
        require_permission(Permission.PLANNING_VIEW)
    ),
    db: Session = Depends(get_db),
):
    """
    Execute the automated Intake Agent and Planning Agent LangGraph workflow.
    Validates customer request, enforces workload < 5, ranks technicians
    organization-by-organization, and returns total eligible count + top 3 technicians.
    """
    from app.services.ai.FieldOpsAI.graph import execute_fieldops_workflow

    res = execute_fieldops_workflow(data.model_dump(), db=db, job_id=data.job_id)
    if not res.get("valid", False):
        raise HTTPException(
            status_code=400,
            detail={
                "valid": False,
                "error_type": res.get("error_type", "unclear"),
                "field": res.get("field", "service"),
                "message": res.get("message", "Validation failed."),
                "detected_value": res.get("detected_value"),
                "expected_value": res.get("expected_value"),
            },
        )
    return res


# ---------------------------------------------------------------------------
# Route Optimization Proposal Endpoints
# ---------------------------------------------------------------------------


class RouteOptimizationRequest(schemas.BaseModel):
    technician_id: Optional[str] = None
    job_ids: Optional[list[int]] = None
    job_id: Optional[int] = None
    candidate_technician_ids: Optional[list[str | int]] = None
    traffic_model: str = "best_guess"
    allow_fallback: bool = True


def _map_route_optimization_exception(exc: MapsAPIException) -> HTTPException:
    code = str(getattr(exc, "status_code", "maps_error") or "maps_error")
    detail = str(getattr(exc, "message", "Map provider error"))
    if code == "INVALID_REQUEST":
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)
    if code in ("maps_quota", "OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"):
        return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail)
    if code == "maps_timeout":
        return HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=detail)
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


@router.get(
    "/planning/route-optimization/status",
    summary="Get Route Optimization Status",
    description="Returns canonical status contract for Add route optimization.",
)
def get_planning_route_optimization_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
) -> dict[str, str]:
    """Return canonical status contract for Add route optimization."""
    _ = current_user
    return get_route_optimization_status()


@router.get(
    "/planning/route-optimization/config",
    summary="Get Route Optimization Configuration",
    description="Returns runtime configuration and domain boundary rules for route optimization.",
)
def get_planning_route_optimization_config_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
):
    """Return route optimization configuration scoped to the authenticated tenant."""
    if x_tenant_id is not None and x_tenant_id.strip() != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )
    return get_route_optimization_config(
        tenant_id=current_user.tenant_id,
        correlation_id=correlation_id,
    )


@router.post(
    "/planning/route-optimization/propose",
    summary="Propose Optimized Route",
    description=(
        "Computes a deterministic, non-mutating route proposal using authoritative "
        "FieldOps job/technician/SLA/emergency rules and Google Maps distance/travel-time signals."
    ),
)
async def post_planning_route_optimization_propose_route(
    payload: RouteOptimizationRequest,
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
    db: Session = Depends(get_db),
    redis_client=Depends(get_redis_client),
):
    """Propose an optimized route without mutating job assignments."""
    if x_tenant_id is not None and x_tenant_id.strip() != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )

    entity_id = (
        str(payload.job_id)
        if payload.job_id is not None
        else payload.technician_id
    )
    maps_client = GoogleMapsClient(
        redis_client,
        tenant_id=current_user.tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    service = RouteOptimizationService(db, redis_client, maps_client=maps_client)
    try:
        if payload.technician_id is not None and payload.job_ids is not None:
            return await service.propose_route_for_technician(
                technician_id=payload.technician_id,
                job_ids=payload.job_ids,
                traffic_model=payload.traffic_model,
                allow_fallback=payload.allow_fallback,
                tenant_id=current_user.tenant_id,
                correlation_id=correlation_id,
            )
        if payload.job_id is not None:
            return await service.propose_technician_route_for_job(
                job_id=payload.job_id,
                candidate_technician_ids=payload.candidate_technician_ids,
                traffic_model=payload.traffic_model,
                allow_fallback=payload.allow_fallback,
                tenant_id=current_user.tenant_id,
                correlation_id=correlation_id,
            )
    except MapsAPIException as exc:
        raise _map_route_optimization_exception(exc) from exc

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="Provide either (technician_id, job_ids) or job_id.",
    )


# ---------------------------------------------------------------------------
# Multi-Job Route Planning Endpoints (/planning/multi-job-route/*)
# ---------------------------------------------------------------------------


@router.get(
    "/planning/multi-job-route/status",
    summary="Get Multi-Job Route Planning Status",
    description="Returns canonical status contract for Add multi-job route planning.",
)
def get_planning_multi_job_route_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
) -> dict[str, str]:
    """Return canonical status contract for Add multi-job route planning."""
    _ = current_user
    return get_multi_job_route_planning_status()


@router.get(
    "/planning/multi-job-route/config",
    summary="Get Multi-Job Route Planning Configuration",
    description="Returns runtime configuration and constraint rules for multi-job route planning.",
)
def get_planning_multi_job_route_config_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
):
    """Return tenant-scoped configuration for multi-job route planning."""
    resolved_tenant_hdr = x_tenant_id if isinstance(x_tenant_id, str) else None
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    if resolved_tenant_hdr is not None and resolved_tenant_hdr.strip() != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )
    return get_multi_job_route_planning_config(
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


@router.post(
    "/planning/multi-job-route/plan",
    response_model=schemas.MultiJobRoutePlanResponse,
    summary="Plan Multi-Job Route",
    description=(
        "Plans a deterministic, non-mutating ordered job sequence for a technician "
        "across multiple eligible same-tenant jobs using travel transitions, fixed appointments, "
        "emergency priority, and SLA constraints."
    ),
)
async def post_planning_multi_job_route_plan_route(
    payload: schemas.MultiJobRoutePlanRequest,
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLANNING_VIEW)),
    db: Session = Depends(get_db),
    redis_client=Depends(get_redis_client),
):
    """Plan an ordered multi-job sequence without mutating assignments."""
    resolved_tenant_hdr = x_tenant_id if isinstance(x_tenant_id, str) else None
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    if resolved_tenant_hdr is not None and resolved_tenant_hdr.strip() != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )

    maps_client = GoogleMapsClient(
        redis_client,
        tenant_id=current_user.tenant_id,
        entity_id=payload.technician_id,
        correlation_id=resolved_corr,
    )
    service = RouteOptimizationService(db, redis_client, maps_client=maps_client)
    try:
        return await service.plan_multi_job_route(
            technician_id=payload.technician_id,
            job_ids=payload.job_ids,
            fixed_job_appointments=payload.fixed_job_appointments,
            traffic_model=payload.traffic_model,
            allow_fallback=payload.allow_fallback,
            max_stops=payload.max_stops,
            tenant_id=current_user.tenant_id,
            correlation_id=resolved_corr,
        )
    except MapsAPIException as exc:
        raise _map_route_optimization_exception(exc) from exc

