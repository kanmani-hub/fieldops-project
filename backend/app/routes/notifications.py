"""
Notification API routes.

Manual technician push and SMS endpoints generate their
recipient-facing content through the production-safe
CommunicationService workflow before calling transport adapters.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from dataclasses import dataclass
from typing import Optional, Sequence
from app.services.sms.delivery_status import SMSDeliveryStatusService
from fastapi import (
    APIRouter,
    Depends,
    Form,
    Header,
    HTTPException,
    Request,
)
from sqlalchemy.orm import Session

from .dispatch import verify_jwt_token
from .technician_portal import _get_tech_for_user
from ..auth.dependencies import (
    AuthenticatedUser,
    require_role,
)
from ..auth.rbac import UserRole
from ..context import correlation_id_ctx
from ..database import get_db
from ..logger import logger
from ..models import (
    Job,
    SMSDelivery,
    Technician,
)
from ..schemas import (
    FCMTokenRegistration,
    NotificationSendRequest,
    NotificationSendResponse,
    SMSSendRequest,
    SMSPreviewRequest,
    SMSSendDirectRequest,
    SMSBulkSendRequest,
)


from ..services.ai.integrations.communication_integration import (
    CommunicationIntegration,
    CommunicationIntegrationError,
)
from ..services.fcm import (
    get_fcm_verification_config,
    get_fcm_verification_status,
    send_job_assignment_notification,
    verify_fcm_integration,
)
from ..services.twilio_sms import (
    send_job_assignment_sms,
)
from app.models import User
from app.models_legacy import NotificationChannelDelivery
from app.services.ai.FieldOpsAI.services.intent_service import IntentService
from app.services.ai.FieldOpsAI.schemas.intent import IntentContext
from app.services.ai.FieldOpsAI.services.realtime_sentiment import (
    RealTimeSentimentScorer,
)
from app.services.inbound_customer_communication import (
    handle_customer_sms,
)
from app.services.inbound_technician_communication import handle_technician_sms
from app.services.communication_delivery import enqueue_tracked_sms
from app.services.socket_manager import sio
from app.services.sms.twilio_service import (
    TwilioSMSService,
    get_twilio_sms_verification_config,
    get_twilio_sms_verification_status,
    verify_twilio_sms_integration,
)
from app.services.notification_services import (
    NotificationDeliveryTracker,
    add_customer_notification_preferences,
    add_notification_delivery_reports,
    add_notification_retry_logic,
    add_notification_templates,
    add_technician_notification_preferences,
    configure_customer_notification_preferences,
    configure_technician_notification_preferences,
    get_customer_notification_preferences_config,
    get_customer_notification_preferences_status,
    get_delivery_tracking_config,
    get_delivery_tracking_status,
    get_notification_delivery_reports_config,
    get_notification_delivery_reports_status,
    get_notification_retry_config,
    get_notification_retry_status,
    get_notification_templates_config,
    get_notification_templates_status,
    get_provider_failure_config,
    get_provider_failure_status,
    get_sendgrid_email_verification_config,
    get_sendgrid_email_verification_status,
    get_technician_notification_preferences_config,
    get_technician_notification_preferences_status,
    handle_provider_failures,
    track_notification_delivery,
    verify_sendgrid_email_integration,
)
from app.tasks import send_sms_async, send_bulk_sms_async


router = APIRouter(
    tags=["Notifications"]
)


# ==========================================================
# Safe Communication Event
# ==========================================================


@dataclass(frozen=True)
class ManualTechnicianNotificationEvent:
    """
    Minimal event required by CommunicationIntegration.

    Technician and customer names are deliberately omitted
    because one manual request may target multiple technicians.
    The generated message must therefore remain generic.
    """

    job_id: str
    tenant_id: str
    to_status: str
    job_title: str

    technician_name: str | None = None
    customer_name: str | None = None
    eta: str | None = None


# ==========================================================
# Dependencies
# ==========================================================


def get_communication_integration(
) -> CommunicationIntegration:
    """
    Create the production communication adapter.

    A FastAPI dependency makes this replaceable in route tests.
    """

    return CommunicationIntegration()


# ==========================================================
# Validation Helpers
# ==========================================================


def _load_tenant_job(
    *,
    db: Session,
    job_id: object,
    tenant_id: str,
) -> Job:
    """
    Load a job using both job ID and tenant ID.

    This prevents a tenant from sending notifications for
    another tenant's job.
    """

    normalized_job_id = str(
        job_id
    ).strip()

    if not normalized_job_id.isdigit():
        raise HTTPException(
            status_code=400,
            detail="job_id must be a numeric job identifier.",
        )

    job = (
        db.query(Job)
        .filter(
            Job.id == int(
                normalized_job_id
            ),
            Job.tenant_id == tenant_id,
        )
        .first()
    )

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job was not found for this tenant.",
        )

    return job


def _validate_tenant_technicians(
    *,
    db: Session,
    tech_ids: Sequence[object],
    tenant_id: str,
) -> list[str]:
    """
    Validate and normalize all requested technician IDs.

    Every technician must belong to the requesting tenant.
    """

    normalized_ids = list(
        dict.fromkeys(
            str(
                tech_id
            ).strip()
            for tech_id in tech_ids
            if str(
                tech_id
            ).strip()
        )
    )

    if not normalized_ids:
        raise HTTPException(
            status_code=400,
            detail="tech_ids list cannot be empty.",
        )

    if len(normalized_ids) > 50:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot send to more than "
                "50 technicians at once."
            ),
        )

    technicians = (
        db.query(Technician)
        .filter(
            Technician.tech_id.in_(
                normalized_ids
            ),
            Technician.tenant_id
            == tenant_id,
        )
        .all()
    )

    found_ids = {
        str(
            technician.tech_id
        )
        for technician in technicians
    }

    missing_ids = (
        set(
            normalized_ids
        )
        - found_ids
    )

    if missing_ids:
        # Do not reveal whether the missing technicians exist
        # in another tenant.
        raise HTTPException(
            status_code=404,
            detail=(
                "One or more technicians were not "
                "found for this tenant."
            ),
        )

    return normalized_ids


def _job_title(
    job: Job,
) -> str:
    """
    Return a trusted non-empty job title.
    """

    value = (
        getattr(
            job,
            "service_type",
            None,
        )
        or getattr(
            job,
            "required_skill",
            None,
        )
    )

    normalized = (
        str(
            value
        ).strip()
        if value is not None
        else ""
    )

    if not normalized:
        raise HTTPException(
            status_code=422,
            detail=(
                "The job does not contain a valid "
                "service type or required skill."
            ),
        )

    return normalized


def _job_location(
    job: Job,
) -> str:
    """
    Return the trusted job location used by transport metadata.
    """

    value = getattr(
        job,
        "location",
        None,
    )

    normalized = (
        str(
            value
        ).strip()
        if value is not None
        else ""
    )

    if not normalized:
        raise HTTPException(
            status_code=422,
            detail=(
                "The job does not contain a valid location."
            ),
        )

    return normalized


def _push_priority(
    job: Job,
) -> str:
    """
    Convert FieldOps priority values into transport priority.
    """

    priority = str(
        getattr(
            job,
            "priority",
            "",
        )
        or ""
    ).strip().upper()

    if priority in {
        "HIGH",
        "URGENT",
        "P1",
        "P2",
    }:
        return "HIGH"

    return "NORMAL"


async def _generate_safe_technician_content(
    *,
    communication: CommunicationIntegration,
    job: Job,
    tenant_id: str,
    channel: str,
    correlation_id: str,
):
    """
    Generate guardrail-approved technician content.

    No hardcoded recipient-facing fallback is used here.
    CommunicationService owns fallback selection.
    """

    event = ManualTechnicianNotificationEvent(
        job_id=str(
            job.id
        ),
        tenant_id=tenant_id,
        to_status="ASSIGNED",
        job_title=_job_title(
            job
        ),
    )

    context_token = (
        correlation_id_ctx.set(
            correlation_id
        )
    )

    try:
        return await communication.generate(
            event=event,
            recipient_type="technician",
            channel=channel,
            notification_type=(
                "technician_job_assigned"
            ),
            locale="en",
        )

    except CommunicationIntegrationError as exc:
        logger.error(
            "Safe manual technician notification "
            "generation failed. job_id=%s channel=%s",
            job.id,
            channel,
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Safe notification content could not "
                "be generated."
            ),
        ) from exc

    finally:
        correlation_id_ctx.reset(
            context_token
        )


# ==========================================================
# FCM Token Registration
# ==========================================================


@router.post("/technicians/{id}/fcm-token")
@router.post("/technicians/{id}/push-token")
def register_fcm_token(
    id: str,
    payload: FCMTokenRegistration,
    request: Request,
    x_tenant_id: str = Header(
        ...,
        alias="X-Tenant-ID",
    ),
    current_user: AuthenticatedUser = Depends(
        require_role(UserRole.TECHNICIAN)
    ),
    db: Session = Depends(get_db),
):
    correlation_id = request.headers.get(
        "X-Correlation-ID",
        str(uuid.uuid4()),
    )

    tenant_id = current_user.tenant_id

    log_extra = {
        "correlation_id": correlation_id,
        "tenant_id": tenant_id,
        "tech_id": id,
        "user_id": current_user.user_id,
    }

    # Keep the existing UUID-based route contract.
    try:
        technician_id = str(uuid.UUID(id))
    except (ValueError, TypeError, AttributeError) as exc:
        logger.warning(
            "Invalid technician ID format.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid technician ID format (must be UUID).",
        ) from exc

    # The signed identity is authoritative; the header is only
    # accepted when it matches that authenticated tenant.
    if not tenant_id or x_tenant_id != tenant_id:
        logger.warning(
            "Push token registration tenant mismatch.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied.",
        )

    # Resolve the authenticated user's technician record through
    # the project's existing tenant-scoped mapping.
    technician = _get_tech_for_user(
        db,
        current_user.user_id,
        tenant_id,
    )

    if technician is None:
        logger.warning(
            "Technician not found for token registration.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=404,
            detail="Technician not found.",
        )

    # The URL must identify the technician resolved for this caller.
    try:
        resolved_technician_id = str(
            uuid.UUID(str(technician.tech_id))
        )
    except (ValueError, TypeError, AttributeError):
        logger.error(
            "Resolved technician has an invalid ID format.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=404,
            detail="Technician not found.",
        )

    if resolved_technician_id != technician_id:
        logger.warning(
            "Push token registration technician mismatch.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied.",
        )

    # Expo push tokens are stored in the legacy fcm_token column so existing
    # technician records and notification delivery queries remain compatible.
    technician.fcm_token = payload.token
    technician.device_type = payload.device_type

    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception(
            "Failed to register technician push token.",
            extra=log_extra,
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to register device token.",
        ) from exc

    logger.info(
        "Registered technician push token.",
        extra=log_extra,
    )

    return {
        "status": "registered",
        "tech_id": technician_id,
    }


# ==========================================================
# Safe Manual Push
# ==========================================================


@router.post(
    "/notifications/send-push",
    response_model=NotificationSendResponse,
)
async def send_push_notification(
    payload: NotificationSendRequest,
    request: Request,
    x_tenant_id: str = Header(
        ...,
        alias="X-Tenant-ID",
    ),
    authorization: str = Depends(
        verify_jwt_token
    ),
    db: Session = Depends(
        get_db
    ),
    communication: CommunicationIntegration = Depends(
        get_communication_integration
    ),
):
    _ = authorization

    correlation_id = request.headers.get(
        "X-Correlation-ID",
        str(
            uuid.uuid4()
        ),
    )

    job = _load_tenant_job(
        db=db,
        job_id=payload.job_id,
        tenant_id=x_tenant_id,
    )

    technician_ids = (
        _validate_tenant_technicians(
            db=db,
            tech_ids=payload.tech_ids,
            tenant_id=x_tenant_id,
        )
    )

    safe_result = (
        await _generate_safe_technician_content(
            communication=communication,
            job=job,
            tenant_id=x_tenant_id,
            channel="push",
            correlation_id=(
                correlation_id
            ),
        )
    )

    title = (
        safe_result.decision.title
    )

    if not title:
        raise HTTPException(
            status_code=503,
            detail=(
                "Safe push content did not contain "
                "a notification title."
            ),
        )

    logger.info(
        "Dispatching safe technician push notifications. "
        "job_id=%s recipient_count=%s",
        job.id,
        len(
            technician_ids
        ),
    )

    return await send_job_assignment_notification(
        db=db,
        job_id=str(
            job.id
        ),
        tenant_id=x_tenant_id,
        job_title=_job_title(
            job
        ),
        location=_job_location(
            job
        ),
        tech_ids=technician_ids,
        correlation_id=correlation_id,
        notification_title=title,
        notification_body=(
            safe_result.decision.message
        ),
        notification_type=(
            "technician_job_assigned"
        ),
        priority=_push_priority(
            job
        ),
    )


# ==========================================================
# Safe Manual SMS
# ==========================================================


@router.post(
    "/notifications/send-sms",
    response_model=NotificationSendResponse,
)
async def send_sms_notification(
    payload: SMSSendRequest,
    request: Request,
    x_tenant_id: str = Header(
        ...,
        alias="X-Tenant-ID",
    ),
    authorization: str = Depends(
        verify_jwt_token
    ),
    db: Session = Depends(
        get_db
    ),
    communication: CommunicationIntegration = Depends(
        get_communication_integration
    ),
):
    _ = authorization

    correlation_id = request.headers.get(
        "X-Correlation-ID",
        str(
            uuid.uuid4()
        ),
    )

    job = _load_tenant_job(
        db=db,
        job_id=payload.job_id,
        tenant_id=x_tenant_id,
    )

    technician_ids = (
        _validate_tenant_technicians(
            db=db,
            tech_ids=payload.tech_ids,
            tenant_id=x_tenant_id,
        )
    )

    safe_result = (
        await _generate_safe_technician_content(
            communication=communication,
            job=job,
            tenant_id=x_tenant_id,
            channel="sms",
            correlation_id=(
                correlation_id
            ),
        )
    )

    logger.info(
        "Dispatching safe technician SMS notifications. "
        "job_id=%s recipient_count=%s",
        job.id,
        len(
            technician_ids
        ),
    )

    return await send_job_assignment_sms(
        db=db,
        job_id=str(
            job.id
        ),
        job_title=_job_title(
            job
        ),
        location=_job_location(
            job
        ),
        priority=str(
            getattr(
                job,
                "priority",
                None,
            )
            or "NORMAL"
        ),
        tech_ids=technician_ids,
        correlation_id=correlation_id,
        effective_message=(
            safe_result.decision.message
        ),
        tenant_id=x_tenant_id,
    )


# ==========================================================
# Twilio Webhooks
# ==========================================================


@router.post(
    "/webhooks/twilio-status"
)

async def twilio_status_webhook(
    MessageSid: str = Form(
        ...
    ),
    MessageStatus: str = Form(
        ...
    ),
    ErrorCode: Optional[str] = Form(
        None
    ),

    ErrorMessage: Optional[str] = Form(None),
    
    To: Optional[str] = Form(
        None
    ),
    Price: Optional[float] = Form(
        None
    ),
    db: Session = Depends(
        get_db
    ),
):
    logger.info(
        "Received Twilio status webhook. "
        "sid=%s status=%s",
        MessageSid,
        MessageStatus,
    )

    payload = {
        "MessageSid": MessageSid,
        "MessageStatus": MessageStatus,
        "ErrorCode": ErrorCode,
        "ErrorMessage": ErrorMessage,
        "To": To,
        "Price": Price,
    }

    service = SMSDeliveryStatusService(db)

    delivery = service.process_webhook(
        payload
    )

    channel_delivery = (
        db.query(NotificationChannelDelivery)
        .filter(NotificationChannelDelivery.provider_id == MessageSid)
        .first()
    )
    if channel_delivery:
        status_value = (MessageStatus or "").strip().lower()
        tracked_status = {
            "queued": "queued",
            "sending": "sending",
            "sent": "accepted",
            "delivered": "delivered",
            "failed": "failed",
            "undelivered": "failed",
        }.get(status_value)
        if tracked_status:
            current_status = str(channel_delivery.status or "").lower()
            rank = {
                "queued": 0,
                "sending": 1,
                "accepted": 2,
                "sent": 2,
                "failed": 3,
                "delivered": 3,
            }
            may_advance = rank.get(tracked_status, 0) >= rank.get(current_status, 0)
            if current_status in {"delivered", "failed"} and tracked_status != "delivered":
                may_advance = False
            if may_advance:
                channel_delivery.status = tracked_status
                if tracked_status == "failed" and (ErrorCode or ErrorMessage):
                    channel_delivery.error_message = (
                        f"Twilio {status_value}: {ErrorCode or ErrorMessage}"
                    )[:500]
                elif tracked_status != "failed":
                    channel_delivery.error_message = None
                db.commit()

    if delivery is None:
        logger.warning(
            "SMS delivery record not found. "
            "sid=%s",
            MessageSid,
        )

    # Update the latest Twilio delivery status in Redis.
    try:
        from app.redis_client import get_redis_client

        redis_client = get_redis_client()

        if redis_client:
            redis_client.set(
                f"sms_delivery:{MessageSid}",
                {
                    "sid": MessageSid,
                    "status": MessageStatus,
                    "error_code": ErrorCode,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
                ex=86400,
            )

    except Exception as exc:
        logger.warning(
            "Failed to update SMS delivery status in Redis. sid=%s error=%s",
            MessageSid,
            exc,
        )

    return {
        "status": "ok"
    }


# ==========================================================
# Twilio Inbound Webhook
# ==========================================================


@router.post(
    "/webhooks/twilio-inbound"
)
async def twilio_inbound_webhook(
    MessageSid: str = Form(
        ...
    ),
    From: str = Form(
        ...
    ),
    Body: str = Form(
        ...
    ),
    db: Session = Depends(
        get_db
    ),
):
    _ = MessageSid

    masked_from = (
        f"+{'*' * (len(From) - 5)}"
        f"{From[-4:]}"
        if len(
            From
        )
        > 8
        else "***"
    )

    logger.info(
        "Received Twilio inbound message "
        "from %s.",
        masked_from,
    )

    # ---------------------------------------------------------
    # Technician SMS opt-out handling
    # ---------------------------------------------------------

    stop_keywords = {
        "STOP",
        "UNSUBSCRIBE",
        "CANCEL",
        "QUIT",
        "END",
    }

    technician_matches = (
        db.query(Technician)
        .filter(Technician.phone_number == From)
        .all()
    )
    if len(technician_matches) > 1:
        logger.warning("Inbound SMS sender maps to multiple technician records.")
        return {"status": "ok", "communication": {"status": "sender_ambiguous"}}
    technician_sender = technician_matches[0] if technician_matches else None

    # ---------------------------------------------------------
    # Customer Intent Recognition
    # ---------------------------------------------------------

    customer = (
        db.query(User)
        .filter(
            User.phone_number == From,
            User.role == "customer",
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .first()
    )

    if customer and technician_sender:
        logger.warning("Inbound SMS sender maps to both a customer and technician account.")
        return {"status": "ok", "communication": {"status": "sender_ambiguous"}}

    if (
        technician_sender
        and Body
        and Body.strip().upper() in stop_keywords
    ):
        technician_sender.sms_opt_out = 1
        db.commit()
        logger.info(
            "Technician opted out of SMS. tech_id=%s",
            technician_sender.tech_id,
        )
        return {"status": "ok", "communication": {"status": "opted_out"}}

    customer_stop_keywords = {"STOP", "UNSUBSCRIBE", "QUIT", "END"}
    if customer and Body and Body.strip().upper() in customer_stop_keywords:
        from app.services.ai.FieldOpsAI.repositories.customer_profile_repository import (
            CustomerProfileRepository,
        )
        from app.services.ai.FieldOpsAI.schemas.customer_profile import (
            CustomerPreferenceUpdate,
        )
        from app.services.ai.FieldOpsAI.services.customer_preference_service import (
            CustomerPreferenceService,
        )

        CustomerPreferenceService(
            CustomerProfileRepository(db)
        ).update_preferences(
            tenant_id=str(customer.tenant_id),
            customer_id=str(customer.id),
            payload=CustomerPreferenceUpdate(sms_enabled=False),
            actor_id=str(customer.id),
            actor_source="CUSTOMER",
            correlation_id=correlation_id_ctx.get() or None,
        )
        logger.info(
            "Customer SMS opt-out received; no conversational reply will be sent. "
            "user_id=%s",
            customer.id,
        )
        return {"status": "ok", "communication": {"status": "opted_out"}}

    if customer and Body and Body.strip():
        intent_service = IntentService(
            db=db
        )

        intent_result = intent_service.recognize(
            IntentContext(
                message=Body,
                language="en",
            ),
            tenant_id=customer.tenant_id,
            user_id=customer.id,
            user_email=customer.email,
            role=customer.role,
        )

        logger.info(
            "Customer intent classified. "
            "user_id=%s intent=%s confidence=%.2f",
            customer.id,
            intent_result.intent,
            intent_result.confidence,
        )

        # -----------------------------------------------------
        # Real-Time Sentiment Analysis - Story 12.2
        # -----------------------------------------------------

        customer_job = (
            db.query(Job)
            .filter(
                Job.customer_id == str(customer.id),
                Job.tenant_id == customer.tenant_id,
                Job.status.notin_(
                    ["COMPLETED", "CANCELLED", "CLOSED"]
                ),
            )
            .order_by(Job.updated_at.desc())
            .first()
        )

        sentiment_scorer = RealTimeSentimentScorer(db=db)
        sentiment_result = await sentiment_scorer.score_reply(
            reply_text=Body,
            customer_id=customer.id,
            job_id=customer_job.id if customer_job else None,
            channel="SMS",
            language="en",
            context=None,
            tenant_id=customer.tenant_id,
            source_type="SMS",
            source_id=MessageSid,
        )

        logger.info(
            "Customer sentiment classified. "
            "user_id=%s job_id=%s sentiment=%s confidence=%.2f",
            customer.id,
            customer_job.id if customer_job else None,
            sentiment_result.sentiment if sentiment_result else "SKIPPED",
            sentiment_result.confidence if sentiment_result else 0.0,
        )
        try:
            communication_result = handle_customer_sms(
                db,
                customer=customer,
                body=Body,
                message_sid=MessageSid,
            )
        except Exception as exc:
            logger.exception(
                "Communication Agent could not process inbound customer SMS. "
                "user_id=%s",
                customer.id,
            )
            raise HTTPException(
                status_code=503,
                detail="Unable to process the customer message right now.",
            ) from exc

        logger.info(
            "Inbound customer SMS routed through Communication Agent. "
            "user_id=%s conversation_id=%s status=%s reply_queued=%s",
            customer.id,
            communication_result.get("conversation_id"),
            communication_result.get("status"),
            communication_result.get("reply_queued"),
        )
    elif technician_sender and Body and Body.strip():
        technician_result = handle_technician_sms(
            db,
            technician=technician_sender,
            body=Body,
            message_sid=MessageSid,
        )
        state = technician_result.get("status")
        if state == "job_selection_required":
            enqueue_tracked_sms(
                db,
                tenant_id=str(technician_sender.tenant_id),
                recipient_id=str(technician_result["technician_user_id"]),
                recipient_role="technician",
                technician_id=technician_sender.tech_id,
                to_number=From,
                body=(
                    "You have multiple active jobs. Reply with JOB #<number> "
                    "followed by your message so I can attach it to the right job."
                ),
                source_type="INBOUND_TECH_SMS_CLARIFICATION",
                source_id=MessageSid,
                title="Specify the job for your message",
            )
        elif state == "job_not_assigned_or_chat_unavailable":
            enqueue_tracked_sms(
                db,
                tenant_id=str(technician_sender.tenant_id),
                recipient_id=str(technician_result["technician_user_id"]),
                recipient_role="technician",
                technician_id=technician_sender.tech_id,
                to_number=From,
                body=(
                    "I couldn't match that job to an active assignment. "
                    "Please send this update from the FieldOps technician app."
                ),
                source_type="INBOUND_TECH_SMS_CLARIFICATION",
                source_id=MessageSid,
                title="Job update needs the technician app",
            )
        elif state == "stored":
            try:
                await sio.emit(
                    "job_message",
                    {
                        "job_id": technician_result["job_id"],
                        "message": {
                            "id": technician_result["message_id"],
                            "job_id": technician_result["job_id"],
                            "sender_user_id": technician_result["sender_user_id"],
                            "sender_role": technician_result["sender_role"],
                            "body": technician_result["body"],
                            "created_at": technician_result["created_at"],
                            "delivered_at": None,
                            "read_at": None,
                            "is_mine": False,
                        },
                    },
                    room=f"user_{technician_result['customer_user_id']}",
                )
            except Exception:
                logger.exception(
                    "Could not broadcast inbound technician SMS to the customer. "
                    "job_id=%s",
                    technician_result.get("job_id"),
                )
        logger.info(
            "Inbound technician SMS handled. tech_id=%s status=%s job_id=%s",
            technician_sender.tech_id,
            state,
            technician_result.get("job_id"),
        )
    return {
        "status": "ok",
        **(
            {
                "communication": communication_result,
            }
            if customer and Body and Body.strip()
            else {}
        ),
        **(
            {"communication": technician_result}
            if technician_sender and not customer and Body and Body.strip()
            else {}
        ),
    }


@router.post("/sms/preview")
def preview_sms(
    payload: SMSPreviewRequest,
):
    # Preview validates the SMS but never sends it through Twilio.
    service = TwilioSMSService()

    try:
        return service.preview_sms(
            to_number=payload.to_number,
            body=payload.body,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        )

@router.post("/sms/send")
def queue_sms(
    payload: SMSSendDirectRequest,
):
    # Validate the SMS before putting it into the background queue.
    service = TwilioSMSService()

    try:
        service.preview_sms(
            to_number=payload.to_number,
            body=payload.body,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        )

    # Queue the actual Twilio delivery so the API stays non-blocking.
    task = send_sms_async.delay(
        to_number=payload.to_number,
        body=payload.body,
        from_number=payload.from_number,
    )

    return {
        "success": True,
        "status": "queued",
        "task_id": task.id,
    }

@router.post("/sms/send-bulk")
def queue_bulk_sms(
    payload: SMSBulkSendRequest,
):
    # Validate the message and every recipient before queueing.
    service = TwilioSMSService()

    if not payload.recipients:
        raise HTTPException(
            status_code=422,
            detail="Recipients list cannot be empty",
        )

    if len(payload.recipients) > 50:
        raise HTTPException(
            status_code=422,
            detail="Cannot send to more than 50 recipients at once",
        )

    try:
        for recipient in payload.recipients:
            service.validate_phone_number(recipient)

        if not payload.body or not payload.body.strip():
            raise ValueError("SMS body cannot be empty")

        if len(payload.body) > 160:
            raise ValueError("SMS body cannot exceed 160 characters")

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        )

    # Queue bulk delivery so the API remains non-blocking.
    task = send_bulk_sms_async.delay(
        recipients=payload.recipients,
        body=payload.body,
        from_number=payload.from_number,
    )

    return {
        "success": True,
        "status": "queued",
        "recipient_count": len(payload.recipients),
        "task_id": task.id,
    }


# ==========================================================
# FCM Integration Verification Endpoints
# ==========================================================


@router.get("/notifications/fcm/verify")
def get_fcm_verification_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status for Verify FCM integration."""
    _ = authorization
    return get_fcm_verification_status()


@router.get("/notifications/fcm/config")
def get_fcm_verification_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return sanitized FCM configuration and credential verification status."""
    _ = authorization
    return get_fcm_verification_config()


@router.post("/notifications/fcm/verify")
def post_verify_fcm_integration_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Verify FCM integration end-to-end (credentials, payload limits, and tenant technician token)."""
    _ = authorization
    body = payload or {}
    return verify_fcm_integration(
        db=db,
        tenant_id=x_tenant_id or body.get("tenant_id"),
        tech_id=body.get("tech_id"),
        title=body.get("title"),
        body=body.get("body"),
        run_checks=True,
    )


# ==========================================================
# Twilio SMS Integration Verification Endpoints
# ==========================================================


@router.get("/notifications/sms/verify")
def get_twilio_sms_verification_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status for Verify Twilio SMS integration."""
    _ = authorization
    return get_twilio_sms_verification_status()


@router.get("/notifications/sms/config")
def get_twilio_sms_verification_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return sanitized Twilio SMS configuration and credential verification status."""
    _ = authorization
    return get_twilio_sms_verification_config()


@router.post("/notifications/sms/verify")
def post_verify_twilio_sms_integration_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
):
    """Verify Twilio SMS integration (credentials, E.164 normalization, length limits, dry-run/test mode)."""
    _ = authorization
    body = payload or {}
    return verify_twilio_sms_integration(
        phone_number=body.get("phone_number"),
        body=body.get("body"),
        tenant_id=x_tenant_id or body.get("tenant_id"),
        correlation_id=body.get("correlation_id"),
        run_checks=True,
    )


# ==========================================================
# SendGrid Email Integration Verification Endpoints
# ==========================================================


@router.get("/notifications/email/verify")
def get_sendgrid_email_verification_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status for Verify SendGrid email integration."""
    _ = authorization
    return get_sendgrid_email_verification_status()


@router.get("/notifications/email/config")
def get_sendgrid_email_verification_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return sanitized SendGrid email configuration and credential verification status."""
    _ = authorization
    return get_sendgrid_email_verification_config()


@router.post("/notifications/email/verify")
def post_verify_sendgrid_email_integration_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
):
    """Verify SendGrid email integration without logging recipient PII or secrets."""
    _ = authorization
    body = payload or {}
    return verify_sendgrid_email_integration(
        to_email=body.get("to_email"),
        subject=body.get("subject"),
        html_body=body.get("html_body"),
        tenant_id=x_tenant_id or body.get("tenant_id"),
        correlation_id=body.get("correlation_id"),
        run_checks=True,
    )


# ==========================================================
# Notification Delivery Tracking Endpoints
# ==========================================================


@router.get("/notifications/deliveries/tracking")
def get_notification_delivery_tracking_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add notification delivery tracking."""
    _ = authorization
    return get_delivery_tracking_status()


@router.get("/notifications/deliveries/config")
def get_notification_delivery_tracking_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return operational delivery tracking configuration."""
    _ = authorization
    return get_delivery_tracking_config()


@router.get("/notifications/deliveries")
def list_notification_deliveries_endpoint(
    job_id: Optional[str] = None,
    recipient_id: Optional[str] = None,
    channel: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """List tenant-scoped notification delivery lifecycle traces."""
    _ = authorization
    try:
        tracker = NotificationDeliveryTracker(db)
        deliveries = tracker.list_deliveries(
            tenant_id=x_tenant_id,
            job_id=job_id,
            recipient_id=recipient_id,
            channel=channel,
            status=status,
            limit=limit,
        )
        return {
            "status": "TRACKED",
            "tenant_id": x_tenant_id,
            "count": len(deliveries),
            "deliveries": deliveries,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/notifications/deliveries/{delivery_id}")
def get_notification_delivery_by_id_endpoint(
    delivery_id: int,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Get a single tenant-scoped delivery lifecycle trace by ID."""
    _ = authorization
    tracker = NotificationDeliveryTracker(db)
    record = tracker.get_delivery(delivery_id=delivery_id, tenant_id=x_tenant_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Notification delivery not found.")
    return record


@router.post("/notifications/deliveries/track")
def post_track_notification_delivery_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Query or verify notification delivery tracking state through Notification Services."""
    _ = authorization
    body = payload or {}
    try:
        return track_notification_delivery(
            db=db,
            tenant_id=x_tenant_id or body.get("tenant_id"),
            delivery_id=body.get("delivery_id"),
            job_id=body.get("job_id"),
            recipient_id=body.get("recipient_id"),
            channel=body.get("channel"),
            status=body.get("status"),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Notification Retry Logic Endpoints
# ==========================================================


@router.get("/notifications/retry/status")
def get_notification_retry_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add notification retry logic."""
    _ = authorization
    return get_notification_retry_status()


@router.get("/notifications/retry/config")
def get_notification_retry_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return operational notification retry policy configuration."""
    _ = authorization
    return get_notification_retry_config()


@router.post("/notifications/retry/verify")
def post_verify_notification_retry_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Verify bounded notification retry configuration and delivery state safely."""
    _ = authorization
    body = payload or {}
    try:
        return add_notification_retry_logic(
            db=db,
            tenant_id=x_tenant_id or body.get("tenant_id"),
            delivery_id=body.get("delivery_id"),
            max_retries=body.get("max_retries"),
            channel=body.get("channel"),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Customer Notification Preferences Endpoints
# ==========================================================


@router.get("/notifications/preferences/customer/status")
def get_customer_notification_preferences_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add customer notification preferences."""
    _ = authorization
    return get_customer_notification_preferences_status()


@router.get("/notifications/preferences/customer/config")
def get_customer_notification_preferences_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return supported channels, preference states, and mandatory rules config."""
    _ = authorization
    return get_customer_notification_preferences_config()


@router.get("/notifications/preferences/customer/{customer_id}")
def get_customer_notification_preferences_endpoint(
    customer_id: str,
    notification_type: Optional[str] = None,
    mandatory: bool = False,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Read tenant-scoped customer notification preferences and eligible channels."""
    _ = authorization
    from app.services.ai.FieldOpsAI.repositories.customer_profile_repository import (
        CustomerProfileRepository,
    )
    from app.services.ai.FieldOpsAI.services.customer_preference_service import (
        CustomerPreferenceError,
        CustomerPreferenceService,
    )

    try:
        pref_svc = CustomerPreferenceService(CustomerProfileRepository(db))
        prefs = pref_svc.get_preferences(x_tenant_id, customer_id)
        eligibility = pref_svc.get_eligible_channels(
            x_tenant_id,
            customer_id,
            notification_type=notification_type,
            mandatory=mandatory,
        )
        return {
            "status": "CONFIGURED",
            "recipient_type": "customer",
            "preferences": prefs.model_dump(),
            "eligibility": eligibility,
        }
    except (CustomerPreferenceError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.put("/notifications/preferences/customer/{customer_id}")
def update_customer_notification_preferences_endpoint(
    customer_id: str,
    payload: dict,
    request: Request,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Update tenant-scoped customer notification preferences with audit trail."""
    _ = authorization
    from app.services.ai.FieldOpsAI.repositories.customer_profile_repository import (
        CustomerProfileRepository,
    )
    from app.services.ai.FieldOpsAI.schemas.customer_profile import (
        CustomerPreferenceUpdate,
    )
    from app.services.ai.FieldOpsAI.services.customer_preference_service import (
        CustomerPreferenceError,
        CustomerPreferenceService,
    )

    correlation_id = request.headers.get("X-Correlation-ID")
    try:
        update_fields = {
            k: v
            for k, v in payload.items()
            if k not in {"actor_id", "actor_source", "correlation_id"}
        }
        parsed = CustomerPreferenceUpdate(**update_fields)
        pref_svc = CustomerPreferenceService(CustomerProfileRepository(db))
        updated = pref_svc.update_preferences(
            tenant_id=x_tenant_id,
            customer_id=customer_id,
            payload=parsed,
            actor_id=str(payload.get("actor_id") or customer_id),
            actor_source=str(payload.get("actor_source") or "CUSTOMER"),
            correlation_id=correlation_id or payload.get("correlation_id"),
        )
        return {
            "status": "CONFIGURED",
            "recipient_type": "customer",
            "preferences": updated.model_dump(),
        }
    except (CustomerPreferenceError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/notifications/preferences/customer/verify")
def post_verify_customer_notification_preferences_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Verify customer preference evaluation and mandatory operational rules."""
    _ = authorization
    from app.services.ai.FieldOpsAI.services.customer_preference_service import (
        CustomerPreferenceError,
    )

    body = payload or {}
    try:
        return configure_customer_notification_preferences(
            db=db,
            tenant_id=x_tenant_id or body.get("tenant_id"),
            customer_id=body.get("customer_id"),
            channel=body.get("channel"),
            notification_type=body.get("notification_type"),
            mandatory=bool(body.get("mandatory", False)),
            updates=body.get("updates"),
            correlation_id=body.get("correlation_id"),
            run_checks=True,
        )
    except (CustomerPreferenceError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Technician Notification Preferences Endpoints
# ==========================================================


@router.get("/notifications/preferences/technician/status")
def get_technician_notification_preferences_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add technician notification preferences."""
    _ = authorization
    return get_technician_notification_preferences_status()


@router.get("/notifications/preferences/technician/config")
def get_technician_notification_preferences_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return supported technician channels, defaults, cache, and audit config."""
    _ = authorization
    return get_technician_notification_preferences_config()


@router.get("/notifications/preferences/technician/{tech_id}")
def get_technician_notification_preferences_endpoint(
    tech_id: str,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Read tenant-scoped technician notification preferences and eligible channels."""
    _ = authorization
    from app.services.preferences import get_technician_eligible_channels

    try:
        eligibility = get_technician_eligible_channels(
            db, tech_id, tenant_id=x_tenant_id
        )
        if not eligibility["found"]:
            raise HTTPException(status_code=404, detail="Technician not found")
        return {
            "status": "CONFIGURED",
            "recipient_type": "technician",
            "channels": ["push", "sms", "email", "inapp"],
            **eligibility,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.put("/notifications/preferences/technician/{tech_id}")
def update_technician_notification_preferences_endpoint(
    tech_id: str,
    payload: dict,
    request: Request,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Update tenant-scoped technician preferences, persist audit log, and invalidate cache."""
    _ = authorization
    from app.services.preferences import (
        get_technician_eligible_channels,
        update_technician_preferences,
    )

    correlation_id = request.headers.get("X-Correlation-ID")
    try:
        update_fields = {
            k: v
            for k, v in payload.items()
            if k not in {"updated_by", "correlation_id"}
        }
        updated = update_technician_preferences(
            db=db,
            tech_id=tech_id,
            new_prefs=update_fields,
            updated_by=str(payload.get("updated_by") or tech_id),
            tenant_id=x_tenant_id,
            correlation_id=correlation_id or payload.get("correlation_id"),
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Technician not found")
        eligibility = get_technician_eligible_channels(
            db, tech_id, tenant_id=x_tenant_id
        )
        return {
            "status": "CONFIGURED",
            "recipient_type": "technician",
            "channels": ["push", "sms", "email", "inapp"],
            "preferences": updated,
            "eligible_channels": eligibility["eligible_channels"],
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/notifications/preferences/technician/verify")
def post_verify_technician_notification_preferences_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Verify technician preference evaluation and cache invalidation behavior."""
    _ = authorization
    body = payload or {}
    try:
        return configure_technician_notification_preferences(
            db=db,
            tenant_id=x_tenant_id or body.get("tenant_id"),
            tech_id=body.get("tech_id"),
            channel=body.get("channel"),
            new_prefs=body.get("preferences"),
            updated_by=str(body.get("updated_by") or "system"),
            correlation_id=body.get("correlation_id"),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Provider Failure Handling Endpoints
# ==========================================================


@router.get("/notifications/failures/status")
def get_provider_failure_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Handle provider failures."""
    _ = authorization
    return get_provider_failure_status()


@router.get("/notifications/failures/config")
def get_provider_failure_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return provider failure classification, fallback, and escalation configuration."""
    _ = authorization
    return get_provider_failure_config()


@router.post("/notifications/failures/handle")
def post_handle_provider_failure_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Classify and record a notification provider failure without altering job state."""
    _ = authorization
    body = payload or {}
    try:
        return handle_provider_failures(
            db=db,
            provider=body.get("provider"),
            channel=body.get("channel"),
            tenant_id=x_tenant_id or body.get("tenant_id"),
            job_id=body.get("job_id"),
            recipient_id=body.get("recipient_id"),
            delivery_id=body.get("delivery_id"),
            correlation_id=body.get("correlation_id"),
            status_code=body.get("status_code"),
            error_code=body.get("error_code"),
            error_message=body.get("error_message"),
            attempt=int(body.get("attempt") or 1),
            max_retries=int(body.get("max_retries") or 3),
            fallback_channels=body.get("fallback_channels"),
            allow_fallback=bool(body.get("allow_fallback", False)),
            escalate_on_auth=bool(body.get("escalate_on_auth", False)),
            escalate_on_terminal=bool(body.get("escalate_on_terminal", False)),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Validated Notification Templates Endpoints
# ==========================================================


@router.get("/notifications/templates/status")
def get_notification_templates_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add notification templates."""
    _ = authorization
    return get_notification_templates_status()


@router.get("/notifications/templates/config")
def get_notification_templates_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return supported reusable notification templates, variables, and channel limits."""
    _ = authorization
    return get_notification_templates_config()


@router.post("/notifications/templates/render")
def post_render_validated_notification_template_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Validate and render a reusable customer or technician notification template."""
    _ = authorization
    body = payload or {}
    try:
        return add_notification_templates(
            db=db,
            template_id=body.get("template_id"),
            channel=body.get("channel"),
            tenant_id=x_tenant_id or body.get("tenant_id"),
            recipient_id=body.get("recipient_id"),
            job_id=body.get("job_id"),
            correlation_id=body.get("correlation_id"),
            context=body.get("context"),
            locale=str(body.get("locale") or "en"),
            custom_title=body.get("custom_title"),
            custom_body=body.get("custom_body"),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ==========================================================
# Notification Delivery Reports Endpoints
# ==========================================================


@router.get("/notifications/reports/status")
def get_notification_delivery_reports_status_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return canonical status contract for Add notification delivery reports."""
    _ = authorization
    return get_notification_delivery_reports_status()


@router.get("/notifications/reports/config")
def get_notification_delivery_reports_config_endpoint(
    authorization: str = Depends(verify_jwt_token),
):
    """Return supported delivery report scopes, channels, providers, and filters."""
    _ = authorization
    return get_notification_delivery_reports_config()


@router.get("/notifications/reports/delivery")
def get_notification_delivery_report_endpoint(
    channel: Optional[str] = None,
    provider: Optional[str] = None,
    status: Optional[str] = None,
    job_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    filter_correlation_id: Optional[str] = None,
    start_at: Optional[str] = None,
    end_at: Optional[str] = None,
    limit: int = 50,
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Return tenant- and time-range-scoped notification delivery summary report."""
    _ = authorization
    try:
        return add_notification_delivery_reports(
            db=db,
            tenant_id=x_tenant_id,
            start_at=start_at,
            end_at=end_at,
            channel=channel,
            provider=provider,
            status=status,
            job_id=job_id,
            correlation_id=correlation_id,
            filter_correlation_id=filter_correlation_id,
            limit=limit,
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/notifications/reports/delivery")
def post_notification_delivery_report_endpoint(
    payload: Optional[dict] = None,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    authorization: str = Depends(verify_jwt_token),
    db: Session = Depends(get_db),
):
    """Generate a tenant- and time-range-scoped notification delivery summary report."""
    _ = authorization
    body = payload or {}
    try:
        return add_notification_delivery_reports(
            db=db,
            tenant_id=x_tenant_id or body.get("tenant_id"),
            start_at=body.get("start_at"),
            end_at=body.get("end_at"),
            channel=body.get("channel"),
            provider=body.get("provider"),
            status=body.get("status"),
            job_id=body.get("job_id"),
            correlation_id=body.get("correlation_id"),
            filter_correlation_id=body.get("filter_correlation_id"),
            limit=int(body.get("limit") or 50),
            run_checks=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
