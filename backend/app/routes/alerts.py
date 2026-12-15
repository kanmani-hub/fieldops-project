from fastapi import APIRouter, Depends, HTTPException, Header
from sqlalchemy.orm import Session
from datetime import datetime, timezone
import logging

from app.auth.dependencies import AuthenticatedUser, require_permission
from app.auth.rbac import Permission
from app.database import get_db
from app.models import DispatcherAlert
from app.redis_client import get_redis_client
from app.sentiment.audit import SentimentAuditLogger
from app.schemas import AlertAcknowledgeRequest, DispatcherAlertResponse
from app.routes.dispatch import verify_jwt_token
from app.services.integration_alerts import (
    evaluate_integration_alert_thresholds,
    get_integration_failure_alerts_config,
    get_integration_failure_alerts_status,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/alerts",
    tags=["Alerts"]
)


@router.get("/integrations/status")
def get_alerts_integration_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical integration failure alerting contract."""
    _ = current_user
    return get_integration_failure_alerts_status()


@router.get("/integrations/config")
def get_alerts_integration_config_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return integration failure alert thresholds and channels."""
    return get_integration_failure_alerts_config(tenant_id=current_user.tenant_id)


@router.post("/integrations/evaluate")
def post_alerts_integration_evaluate_route(
    provider: str | None = None,
    operation: str | None = None,
    correlation_id: str | None = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """Evaluate integration metrics and persist/route grouped operational alerts."""
    if (
        isinstance(x_tenant_id, str)
        and not getattr(current_user, "is_super_admin", False)
        and x_tenant_id.strip() != current_user.tenant_id
    ):
        raise HTTPException(status_code=403, detail="Tenant access denied")
    return evaluate_integration_alert_thresholds(
        redis_client=redis_client,
        db=db,
        provider=provider,
        operation=operation,
        tenant_id=current_user.tenant_id,
        correlation_id=correlation_id if isinstance(correlation_id, str) else None,
    )

@router.post("/{alert_id}/acknowledge")
def acknowledge_alert(
    alert_id: str, 
    payload: AlertAcknowledgeRequest,
    db: Session = Depends(get_db),
    authorization: str = Depends(verify_jwt_token)
):
    alert = db.query(DispatcherAlert).filter(DispatcherAlert.id == alert_id).first()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
        
    alert.acknowledged = 1 if payload.acknowledged else 0
    if alert.type == "customer_sentiment":
        audit_logger = SentimentAuditLogger(db)

        audit_logger.log_manager_action(
            {
                "tenant_id": alert.tenant_id,
                "job_id": alert.job_id,
                "action": (
                    "acknowledge"
                    if payload.acknowledged
                    else "unacknowledge"
                ),
                "notes": None,
            }
        )
    db.commit()
    
    logger.info(f"Alert {alert_id} acknowledged by user {authorization}")
    return {"message": "Alert acknowledged successfully"}

@router.get("/", response_model=list[DispatcherAlertResponse])
def get_alerts(db: Session = Depends(get_db), authorization: str = Depends(verify_jwt_token)):
    alerts = db.query(DispatcherAlert).order_by(DispatcherAlert.created_at.desc()).limit(50).all()
    
    results = []
    for a in alerts:
        results.append(
            DispatcherAlertResponse(
                alert_id=a.id,
                type=a.type,
                severity=a.severity,
                job_id=str(a.job_id),
                job_title=f"Job {a.job_id}", # In a real scenario we'd join with Job
                attempt_count=a.attempt_count,
                max_attempts=a.max_attempts,
                excluded_technicians=a.excluded_technicians or [],
                recommended_action=a.recommended_action,
                created_at=a.created_at,
                acknowledged=bool(a.acknowledged)
            )
        )
    return results
