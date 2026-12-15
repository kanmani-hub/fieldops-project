from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import PlainTextResponse

from app.auth.dependencies import AuthenticatedUser, require_permission
from app.auth.rbac import Permission
from app.redis_client import get_redis_client
from app.runtime.metrics import MetricsCollector
from app.services.google_maps_client import (
    get_maps_quota_monitoring_config,
    get_maps_quota_monitoring_report,
    get_maps_quota_monitoring_status,
)
from app.services.integration_metrics import (
    format_integration_metrics_prometheus,
    get_integration_metrics_report,
    get_integration_metrics_status,
)
from app.services.integration_alerts import (
    evaluate_integration_alert_thresholds,
    get_integration_failure_alerts_config,
    get_integration_failure_alerts_status,
)
from app.services.provider_health import (
    check_all_providers_health,
    format_provider_health_prometheus,
    get_provider_health_status,
    normalize_health_provider,
)
from app.services.kafka.consumer import DEFAULT_CONSUMER_GROUPS
from app.services.kafka.monitoring import kafka_monitoring
from app.services.consumer_health_checks import ConsumerHealthChecks
from app.services.consumer_dead_letter_topics import ConsumerDeadLetterTopics

router = APIRouter(prefix="/admin/metrics", tags=["Admin Metrics"])
collector = MetricsCollector()


@router.get("")
def get_metrics() -> dict:
    return collector.snapshot()


@router.get("/agents")
def get_agent_metrics() -> dict:
    return collector.agent_snapshot()


@router.get("/tenants")
def get_tenant_metrics() -> dict:
    return collector.tenant_snapshot()


@router.get(
    "/kafka",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_metrics() -> dict:
    broker = await kafka_monitoring.broker_health()
    topics = await kafka_monitoring.topic_health()

    consumer_lag = {}

    for topic, group_id in DEFAULT_CONSUMER_GROUPS.items():
        consumer_lag[topic] = await kafka_monitoring.consumer_lag(
            topic,
            group_id,
        )

    consumers_health = await ConsumerHealthChecks.get_all_consumers_health_summary()

    return {
        "broker": broker,
        "topics": topics,
        "consumer_lag": consumer_lag,
        "consumer_health": consumers_health,
        "operations": kafka_monitoring.snapshot(),
    }


@router.get(
    "/kafka/consumers",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_consumers_health() -> dict:
    return await ConsumerHealthChecks.get_all_consumers_health_summary()


@router.get(
    "/kafka/dlq",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_dlq_metrics() -> dict:
    dlq_service = ConsumerDeadLetterTopics()
    return dlq_service.get_dlq_metrics()


@router.get(
    "/kafka/idempotency",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_idempotency_metrics() -> dict:
    from app.services.consumer_idempotency import ConsumerIdempotency
    return ConsumerIdempotency.get_idempotency_metrics()


@router.get(
    "/kafka/ordering",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_ordering_metrics() -> dict:
    from app.services.consumer_event_ordering import ConsumerEventOrdering
    return ConsumerEventOrdering.get_ordering_metrics()


@router.get(
    "/kafka/replay",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_replay_metrics() -> dict:
    from app.services.consumer_event_replay import ConsumerEventReplay
    return ConsumerEventReplay.get_replay_metrics()


@router.post(
    "/kafka/replay",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def trigger_kafka_event_replay(request_data: dict) -> dict:
    from app.services.consumer_event_replay import ConsumerEventReplay
    consumer = ConsumerEventReplay()
    event_payload = request_data.get("event") or request_data.get("payload") or request_data
    operator_role = request_data.get("operator_role", "admin")
    operator_id = request_data.get("operator_id", "admin_operator")
    force = bool(request_data.get("force", False))
    reason = request_data.get("reason", "Admin API triggered replay")

    result = await consumer.replay_event(
        event_or_payload=event_payload,
        operator_role=operator_role,
        operator_id=operator_id,
        force=force,
        reason=reason,
    )
    return dict(result)


@router.get(
    "/kafka/offsets",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_offset_metrics() -> dict:
    from app.services.consumer_offset_management import ConsumerOffsetManagement
    return ConsumerOffsetManagement.get_offset_metrics()


@router.get(
    "/kafka/idempotency-keys",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_idempotency_key_metrics() -> dict:
    from app.services.idempotency_keys import ConsumerIdempotencyKeys
    return ConsumerIdempotencyKeys.get_idempotency_metrics()


@router.get(
    "/kafka/failed-events",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_failed_event_metrics() -> dict:
    from app.services.failed_event_storage import FailedEventStorage
    return FailedEventStorage.get_storage_metrics()


@router.get(
    "/kafka/schemas",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_schema_metrics() -> dict:
    from app.services.event_schema_versioning import EventSchemaVersioning
    return EventSchemaVersioning.get_schema_metrics()


@router.get(
    "/kafka/dashboard",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_dashboard(
    tenant_id: Optional[str] = Query(default=None, description="Optional tenant ID to filter failed events and recovery"),
) -> dict:
    from app.services.kafka_monitoring_dashboard import KafkaMonitoringDashboard
    dashboard = KafkaMonitoringDashboard()
    return await dashboard.get_dashboard_summary(tenant_id=tenant_id)


@router.get(
    "/kafka/dashboard/metrics",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_dashboard_metrics() -> dict:
    from app.services.kafka_monitoring_dashboard import KafkaMonitoringDashboard
    return KafkaMonitoringDashboard.get_dashboard_metrics()


@router.get(
    "/kafka/broker-restart/metrics",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_broker_restart_metrics() -> dict:
    from app.services.broker_restart_recovery import BrokerRestartRecovery
    return BrokerRestartRecovery.get_restart_metrics()


@router.post(
    "/kafka/broker-restart/simulate",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def simulate_kafka_broker_restart() -> dict:
    from app.services.broker_restart_recovery import BrokerRestartRecovery
    coordinator = BrokerRestartRecovery()
    return await coordinator.simulate_broker_restart()

@router.get(
    "/kafka/consumer-recovery/metrics",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_consumer_recovery_metrics() -> dict:
    from app.services.consumer_recovery import ConsumerRecoveryCoordinator
    return ConsumerRecoveryCoordinator.get_recovery_metrics()


@router.post(
    "/kafka/consumer-recovery/simulate",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def simulate_kafka_consumer_recovery() -> dict:
    from app.services.consumer_recovery import ConsumerRecoveryCoordinator
    coordinator = ConsumerRecoveryCoordinator()
    return await coordinator.simulate_consumer_recovery()

@router.get(
    "/kafka/failure-recovery/metrics",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_failure_recovery_metrics() -> dict:
    from app.services.kafka_failure_recovery import KafkaFailureRecoveryCoordinator
    return KafkaFailureRecoveryCoordinator.get_failure_metrics()


@router.post(
    "/kafka/failure-recovery/simulate",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def simulate_kafka_failure_recovery(
    failure_mode: str = Query(default="all", description="Failure mode to simulate: broker, network, downstream, all"),
    event_id: Optional[str] = Query(default=None, description="Optional specific event ID"),
) -> dict:
    from app.services.kafka_failure_recovery import KafkaFailureRecoveryCoordinator
    coordinator = KafkaFailureRecoveryCoordinator()
    return await coordinator.simulate_kafka_failure_recovery(failure_mode=failure_mode, event_id=event_id)


@router.get(
    "/kafka/failure-recovery/evidence",
    dependencies=[
        Depends(
            require_permission(
                Permission.PLATFORM_HEALTH
            )
        )
    ],
)
async def get_kafka_failure_recovery_evidence(
    event_id: Optional[str] = Query(default=None, description="Optional specific event ID to filter evidence"),
) -> list:
    from app.services.kafka_failure_recovery import KafkaFailureRecoveryCoordinator
    coordinator = KafkaFailureRecoveryCoordinator()
    return coordinator.get_evidence(event_id=event_id)


@router.get("/maps/status")
def get_maps_quota_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical status contract for Google Maps API quota monitoring."""
    _ = current_user
    return get_maps_quota_monitoring_status()


@router.get("/maps/config")
def get_maps_quota_config_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return tenant-scoped runtime configuration for Google Maps quota monitoring."""
    resolved_tenant_hdr = x_tenant_id if isinstance(x_tenant_id, str) else None
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    if (
        resolved_tenant_hdr is not None
        and not getattr(current_user, "is_super_admin", False)
        and resolved_tenant_hdr.strip() != current_user.tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )
    return get_maps_quota_monitoring_config(
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


@router.get("/maps/quota")
def get_maps_quota_metrics_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """Return aggregated Google Maps API calls, cache hits, latency, and rate-limit failure metrics."""
    resolved_tenant_hdr = x_tenant_id if isinstance(x_tenant_id, str) else None
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    if (
        resolved_tenant_hdr is not None
        and not getattr(current_user, "is_super_admin", False)
        and resolved_tenant_hdr.strip() != current_user.tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant access denied",
        )
    return get_maps_quota_monitoring_report(
        redis_client,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


def _enforce_metrics_tenant_access(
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


@router.get("/providers/status")
def get_providers_health_status_metric_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical provider health monitoring status."""
    _ = current_user
    return get_provider_health_status()


@router.get("/providers/health")
def get_providers_health_metric_route(
    provider: Optional[str] = Query(default=None),
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """Expose sanitized third-party provider readiness and availability for monitoring."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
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


@router.get("/providers/prometheus", response_class=PlainTextResponse)
def get_providers_health_prometheus_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> str:
    """Export provider health gauges in Prometheus exposition format."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    report = check_all_providers_health(
        redis_client=redis_client,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )
    return format_provider_health_prometheus(report)


@router.get("/integrations/status")
def get_integration_metrics_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical status contract for integration metrics."""
    _ = current_user
    return get_integration_metrics_status()


@router.get("/integrations")
def get_integration_metrics_route(
    provider: Optional[str] = Query(default=None),
    operation: Optional[str] = Query(default=None),
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """Expose low-cardinality provider and operation integration metrics."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    return get_integration_metrics_report(
        redis_client,
        provider=provider,
        operation=operation,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


@router.get("/integrations/prometheus", response_class=PlainTextResponse)
def get_integration_metrics_prometheus_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> str:
    """Export third-party integration metrics in Prometheus exposition format."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    report = get_integration_metrics_report(
        redis_client,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )
    return format_integration_metrics_prometheus(report)


@router.get("/integrations/alerts/status")
def get_integration_alerts_status_route(
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return canonical status contract for integration failure alerts."""
    _ = current_user
    return get_integration_failure_alerts_status()


@router.get("/integrations/alerts/config")
def get_integration_alerts_config_route(
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
) -> dict:
    """Return tenant-scoped threshold configuration for integration failure alerts."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    return get_integration_failure_alerts_config(
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )


@router.post("/integrations/alerts/evaluate")
def evaluate_integration_alerts_route(
    provider: Optional[str] = Query(default=None),
    operation: Optional[str] = Query(default=None),
    correlation_id: Optional[str] = Header(None, alias="X-Correlation-ID"),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    current_user: AuthenticatedUser = Depends(require_permission(Permission.PLATFORM_HEALTH)),
    redis_client=Depends(get_redis_client),
) -> dict:
    """Evaluate integration metrics against thresholds and emit grouped operational alerts."""
    _enforce_metrics_tenant_access(current_user, x_tenant_id)
    resolved_corr = correlation_id if isinstance(correlation_id, str) else None
    return evaluate_integration_alert_thresholds(
        redis_client=redis_client,
        provider=provider,
        operation=operation,
        tenant_id=current_user.tenant_id,
        correlation_id=resolved_corr,
    )

