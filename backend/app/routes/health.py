from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from app.auth.dependencies import AuthenticatedUser, require_permission
from app.auth.rbac import Permission
from app.redis_client import get_redis_client
from app.services.provider_health import (
    DEFAULT_PROVIDER_HEALTH_CONFIG,
    check_all_providers_health,
    get_provider_health_config,
    get_provider_health_status,
    normalize_health_provider,
)

router = APIRouter(tags=["Health & Readiness"])


def _enforce_health_tenant_scope(
    current_user: AuthenticatedUser,
    x_tenant_id: Optional[str],
) -> None:
    resolved_tenant_hdr = x_tenant_id if isinstance(x_tenant_id, str) else None
    if (
        resolved_tenant_hdr is not None
        and not getattr(current_user, "is_super_admin", False)
        and resolved_tenant_hdr.strip() != current_user.tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )


@router.get("/health")
def get_platform_liveness_health() -> dict:
    """Lightweight liveness check without exposing credentials or secrets."""
    return {
        "status": "ok",
        "provider_health": DEFAULT_PROVIDER_HEALTH_CONFIG["status"],
        "health_states": list(DEFAULT_PROVIDER_HEALTH_CONFIG["health_states"]),
    }


@router.get("/health/providers/status")
def get_provider_health_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical status contract for Add provider health checks."""
    _ = current_user
    return get_provider_health_status()


@router.get("/health/providers/config")
def get_provider_health_config_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return tenant-scoped operational configuration for provider health checks."""
    _enforce_health_tenant_scope(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    return get_provider_health_config(
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


@router.get("/health/providers")
def get_providers_health_route(
    provider: Optional[str] = Query(default=None, description="Optional provider filter: fcm, twilio, sendgrid, google_maps"),
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """
    Evaluate non-destructive configuration readiness and availability across
    FCM, Twilio, SendGrid, and Google Maps without performing unsafe live operations.
    """
    _enforce_health_tenant_scope(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    providers_arg = None
    if provider is not None:
        try:
            providers_arg = [normalize_health_provider(provider)]
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

    return check_all_providers_health(
        providers=providers_arg,
        redis_client=redis_client,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )
