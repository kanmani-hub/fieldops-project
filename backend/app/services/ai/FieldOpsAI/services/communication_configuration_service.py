"""
communication_configuration_service.py

Authoritative domain service for system-wide communication channel configuration.

Story 14.3 — Cache-aside with bounded staleness
-----------------------------------------------
get_channel_configuration now implements a cache-aside pattern:

  1. Normalize and validate the channel.
  2. Build the single namespaced cache key.
  3. Attempt Redis GET.
  4. Valid payload → return cached configuration without querying the database.
  5. Cache miss / corrupt payload / Redis failure → query the database.
  6. Valid database row → write to Redis with SETEX(60) then return.
  7. Redis SETEX failure → still return the valid database result.
  8. Missing row (compatibility default) → return default, do NOT cache.
  9. Database exception → return CONFIGURATION_UNAVAILABLE, do NOT cache.

evaluate_delivery calls get_channel_configuration so all delivery paths
benefit from the cache automatically.  The cache is the only Redis touch
point; no provider adapter reads Redis directly.

Story 14.3 does NOT implement:
- environment overrides (Story 14.5)

Story 14.4 Implementation details:
- post-commit exact-key invalidation
- SETEX fallback
- 60-second bounded staleness only when both Redis commands fail asymmetrically
- database-only behavior when Redis is unavailable
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any, Optional

import datetime

from sqlalchemy.orm import Session

from ..schemas.communication_configuration import (
    CommunicationChannelState,
    CommunicationMessageCategory,
    DeliveryDecision,
    CommunicationConfigurationResponse,
    CommunicationConfigurationCachePayload,
    _CACHE_PAYLOAD_MAX_BYTES,
    normalize_channel,
    UnsupportedCommunicationChannelError,
    CommunicationConfigurationNotFoundError,
    CommunicationConfigurationUnavailableError,
    CommunicationConfigurationConflictError,
)
from ..repositories.communication_configuration_repository import (
    CommunicationConfigurationRepository,
)
from app.models import CommunicationConfigurationAudit

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache key namespace — matches project convention fieldops:{domain}:v1:{detail}
# ---------------------------------------------------------------------------
_CACHE_KEY_PREFIX = "fieldops:communication-config:v1"
_OVERRIDE_ENV_BY_CHANNEL = {
    "SMS": "FIELDOPS_SMS_EMERGENCY_OVERRIDE",
    "EMAIL": "FIELDOPS_EMAIL_EMERGENCY_OVERRIDE",
}

_OVERRIDE_MAX_LENGTH = 20

_STATE_RESTRICTIVENESS = {
    CommunicationChannelState.ENABLED: 0,
    CommunicationChannelState.EMERGENCY_ONLY: 1,
    CommunicationChannelState.DISABLED: 2,
}


class CommunicationConfigurationService:
    """
    System-wide communication channel configuration domain service.

    Accepts an optional Redis client for cache-aside reads (Story 14.3).
    When redis_client is None the service operates database-only, which
    preserves Stories 14.1/14.2 semantics exactly.
    """

    CACHE_TTL_SECONDS: int = 60

    def __init__(
        self,
        repository: CommunicationConfigurationRepository,
        db: Session,
        redis_client=None,
        environment: Optional[Mapping[str, object]] = None,
    ) -> None:
        self.repository = repository
        self.db = db
        self._redis = redis_client
        self._environment = (
            environment
            if environment is not None
            else os.environ
        )

    # ------------------------------------------------------------------
    # Private: cache key
    # ------------------------------------------------------------------

    @staticmethod
    def _cache_key(channel: str) -> str:
        """
        Build a safe, namespaced Redis key for a normalized channel.

        channel must already be normalized (uppercase, validated).
        The key contains no tenant ID, actor ID, PII, or message content.
        """
        return f"{_CACHE_KEY_PREFIX}:{channel.lower()}"

    # ------------------------------------------------------------------
    # Private: Redis helpers (all failures are safe-logged and suppressed)
    # ------------------------------------------------------------------

    def _cache_get(self, key: str) -> Optional[CommunicationConfigurationCachePayload]:
        """
        Attempt to read and validate a cache entry.

        Returns the validated payload, or None on any failure, including:
        - Redis unavailable
        - Redis timeout
        - Missing key
        - Invalid / corrupt JSON
        - Failed schema validation
        - Oversized payload
        - Wrong schema_version or channel
        """
        if self._redis is None:
            return None
        try:
            raw = self._redis.get(key)
        except Exception:
            logger.warning(
                "communication_config_cache_error operation=get redis_available=False",
            )
            return None

        if raw is None:
            return None

        # Oversized guard — do not log raw value
        if isinstance(raw, (str, bytes)) and len(raw) > _CACHE_PAYLOAD_MAX_BYTES:
            logger.warning(
                "communication_config_cache_invalid reason=oversized",
            )
            self._cache_delete(key)
            return None

        try:
            data = json.loads(raw)
        except Exception:
            logger.warning(
                "communication_config_cache_invalid reason=invalid_json",
            )
            self._cache_delete(key)
            return None

        if not isinstance(data, dict):
            logger.warning(
                "communication_config_cache_invalid reason=non_object_json",
            )
            self._cache_delete(key)
            return None

        try:
            payload = CommunicationConfigurationCachePayload.model_validate(data)
        except Exception:
            logger.warning(
                "communication_config_cache_invalid reason=schema_validation_failed",
            )
            self._cache_delete(key)
            return None

        return payload

    def _cache_set(
        self,
        key: str,
        channel: str,
        config,
    ) -> bool:
        """
        Write a validated configuration row to the cache with TTL=60.

        Failures are logged and suppressed — the caller returns the valid
        database result regardless.
        """
        if self._redis is None:
            return False
        try:
            # Build the payload from the authoritative ORM row
            updated_at = config.updated_at
            if updated_at is not None and updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)

            payload = CommunicationConfigurationCachePayload(
                schema_version=1,
                channel=channel,
                state=CommunicationChannelState(config.state),
                revision=config.revision,
                updated_at=updated_at,
                updated_by=config.updated_by,
            )
            serialized = payload.model_dump_json()
            self._redis.setex(key, self.CACHE_TTL_SECONDS, serialized)
            return True
        except Exception:
            logger.warning(
                "communication_config_cache_error operation=setex",
            )
            return False

    def _cache_delete(self, key: str) -> bool:
        """Safe single-key deletion for corrupt-cache cleanup and invalidation."""
        if self._redis is None:
            return False
        try:
            self._redis.delete(key)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Private: build response from cache payload
    # ------------------------------------------------------------------

    @staticmethod
    def _payload_to_response(
        payload: CommunicationConfigurationCachePayload,
    ) -> CommunicationConfigurationResponse:
        return CommunicationConfigurationResponse(
            channel=payload.channel,
            state=payload.state,
            revision=payload.revision,
            updated_at=payload.updated_at,
            updated_by=payload.updated_by,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_channel_configuration(self, channel: str) -> CommunicationConfigurationResponse:
        """
        Return the current channel configuration.

        Cache-aside algorithm (Story 14.3):
          1. Validate the channel.
          2. Check Redis for a valid cached payload → return on hit.
          3. On miss / invalid / Redis failure → query the database.
          4. Valid DB row → populate cache with SETEX(60) → return.
          5. Missing row → return compatibility default, do NOT cache.
          6. DB exception → re-raise (caller handles as 503).
        """
        channel = normalize_channel(channel)
        key = self._cache_key(channel)

        # Step 2: cache read
        payload = self._cache_get(key)
        if payload is not None:
            # Validate the payload channel matches the requested channel
            if payload.channel != channel:
                logger.warning(
                    "communication_config_cache_invalid reason=channel_mismatch",
                )
                self._cache_delete(key)
                # fall through to database
            else:
                logger.debug(
                    "communication_config_cache_hit channel=%s revision=%s",
                    channel,
                    payload.revision,
                )
                return self._payload_to_response(payload)

        # Step 3–6: database read
        config = self.repository.get_by_channel(channel)
        if not config:
            # Compatibility default — NOT cached (row may appear later)
            logger.debug(
                "communication_config_cache_miss channel=%s result=compatibility_default",
                channel,
            )
            return CommunicationConfigurationResponse(
                channel=channel,
                state=CommunicationChannelState.ENABLED,
                revision=0,
                updated_at=datetime.datetime.now(datetime.timezone.utc),
                updated_by="system_default",
            )

        # Populate cache (Step 4)
        self._cache_set(key, channel, config)

        logger.debug(
            "communication_config_cache_miss channel=%s revision=%s",
            channel,
            config.revision,
        )
        return self._to_response(config)

    def update_channel_state(
        self,
        channel: str,
        new_state: CommunicationChannelState,
        actor_id: str,
        actor_tenant_id: str,
        reason: str,
        correlation_id: str = None,
    ) -> CommunicationConfigurationResponse:
        """
        Atomically update channel state and write an audit record.

        Features:
        - post-commit exact-key invalidation
        - SETEX fallback
        - database-only behavior when Redis is unavailable
        """
        channel = normalize_channel(channel)
        reason = reason.strip()
        if not 10 <= len(reason) <= 500:
            raise CommunicationConfigurationConflictError(
                "Invalid configuration change reason."
            )

        try:
            config = self.repository.get_by_channel(channel, for_update=True)
            if not config:
                raise CommunicationConfigurationNotFoundError(channel)

            previous_state = config.state
            previous_revision = config.revision

            if previous_state == new_state.value:
                return self._to_response(config)

            self.repository.update_state(config, new_state.value, actor_id)

            audit = CommunicationConfigurationAudit(
                tenant_id=actor_tenant_id,
                channel=channel,
                previous_state=previous_state,
                new_state=new_state.value,
                previous_revision=previous_revision,
                new_revision=config.revision,
                actor_id=actor_id,
                actor_tenant_id=actor_tenant_id,
                reason=reason,
                correlation_id=correlation_id,
            )
            self.repository.add_audit(audit)

            self.db.flush()
            self.db.refresh(config)
            
            response = self._to_response(config)
            
            self.db.commit()
            
        except (
            UnsupportedCommunicationChannelError,
            CommunicationConfigurationNotFoundError,
            CommunicationConfigurationConflictError,
        ):
            self.db.rollback()
            raise

        except Exception:
            self.db.rollback()
            raise CommunicationConfigurationUnavailableError(
                "Communication configuration unavailable."
            ) from None

        cache_key = self._cache_key(channel)
        delete_success = self._cache_delete(cache_key)
        if not delete_success:
            set_success = self._cache_set(cache_key, channel, response)
            if not set_success:
                logger.warning(
                    "cache_sync_degraded operation=delete channel=%s result=failure",
                    channel
                )

        return response

    def evaluate_delivery(
        self,
        channel: str,
        category: CommunicationMessageCategory = (
            CommunicationMessageCategory.STANDARD
        ),
    ) -> DeliveryDecision:
        """
        Evaluate delivery using persistent configuration and
        the restrictive Story 14.5 environment override.
        """

        channel = normalize_channel(channel)

        try:
            category = CommunicationMessageCategory(category)
        except (TypeError, ValueError):
            category = CommunicationMessageCategory.STANDARD

        (
            override_active,
            override_state,
            override_reason,
        ) = self._parse_environment_override(channel)

        # Invalid environment values fail closed immediately.
        if override_active and override_state is None:
            return DeliveryDecision(
                allowed=False,
                channel=channel,
                state=CommunicationChannelState.DISABLED,
                category=category,
                reason_code=override_reason,
                revision=0,
                persistent_state=None,
                override_active=True,
                effective_state=(
                    CommunicationChannelState.DISABLED.value
                ),
                policy_source="environment",
            )

        persistent_state = None
        revision = 0
        configuration_failed = False

        try:
            config = self.get_channel_configuration(channel)
            revision = config.revision
            persistent_state = CommunicationChannelState(
                config.state
            )
        except Exception:
            configuration_failed = True

        # DISABLED is always the most restrictive state.
        # It can safely block even when Redis or the DB is down.
        if (
            override_active
            and override_state
            == CommunicationChannelState.DISABLED
        ):
            return DeliveryDecision(
                allowed=False,
                channel=channel,
                state=CommunicationChannelState.DISABLED,
                category=category,
                reason_code="ENV_OVERRIDE_DISABLED",
                revision=revision,
                persistent_state=(
                    persistent_state.value
                    if persistent_state is not None
                    else None
                ),
                override_active=True,
                effective_state=(
                    CommunicationChannelState.DISABLED.value
                ),
                policy_source="environment",
            )

        # EMERGENCY_ONLY cannot allow anything when the
        # persistent configuration is unavailable.
        if configuration_failed or persistent_state is None:
            return DeliveryDecision(
                allowed=False,
                channel=channel,
                state=CommunicationChannelState.DISABLED,
                category=category,
                reason_code="CONFIGURATION_UNAVAILABLE",
                revision=0,
                persistent_state=None,
                override_active=override_active,
                effective_state=(
                    CommunicationChannelState.DISABLED.value
                ),
                policy_source="fallback",
            )

        restrictiveness = {
            CommunicationChannelState.ENABLED: 1,
            CommunicationChannelState.EMERGENCY_ONLY: 2,
            CommunicationChannelState.DISABLED: 3,
        }

        if (
            override_active
            and override_state is not None
            and restrictiveness[override_state]
            > restrictiveness[persistent_state]
        ):
            effective_state = override_state
            policy_source = "environment"
        else:
            effective_state = persistent_state
            policy_source = "persistent"

        if effective_state == CommunicationChannelState.ENABLED:
            reason_code = (
                "COMPATIBILITY_DEFAULT"
                if revision == 0
                else f"{channel}_ENABLED"
            )

            return DeliveryDecision(
                allowed=True,
                channel=channel,
                state=effective_state,
                category=category,
                reason_code=reason_code,
                revision=revision,
                persistent_state=persistent_state.value,
                override_active=override_active,
                effective_state=effective_state.value,
                policy_source=policy_source,
            )

        if effective_state == CommunicationChannelState.DISABLED:
            return DeliveryDecision(
                allowed=False,
                channel=channel,
                state=effective_state,
                category=category,
                reason_code=f"{channel}_DISABLED",
                revision=revision,
                persistent_state=persistent_state.value,
                override_active=override_active,
                effective_state=effective_state.value,
                policy_source=policy_source,
            )

        if category == CommunicationMessageCategory.EMERGENCY:
            reason_code = (
                "ENV_OVERRIDE_EMERGENCY_ALLOWED"
                if policy_source == "environment"
                else f"{channel}_EMERGENCY_ALLOWED"
            )

            return DeliveryDecision(
                allowed=True,
                channel=channel,
                state=effective_state,
                category=category,
                reason_code=reason_code,
                revision=revision,
                persistent_state=persistent_state.value,
                override_active=override_active,
                effective_state=effective_state.value,
                policy_source=policy_source,
            )

        reason_code = (
            "ENV_OVERRIDE_EMERGENCY_REQUIRED"
            if policy_source == "environment"
            else f"{channel}_EMERGENCY_REQUIRED"
        )

        return DeliveryDecision(
            allowed=False,
            channel=channel,
            state=effective_state,
            category=category,
            reason_code=reason_code,
            revision=revision,
            persistent_state=persistent_state.value,
            override_active=override_active,
            effective_state=effective_state.value,
            policy_source=policy_source,
        )
    def _parse_environment_override(
        self,
        channel: str,
    ) -> tuple[
        bool,
        Optional[CommunicationChannelState],
        str,
    ]:
        """
        Return:
            override_active
            override_state
            reason_code

        Invalid overrides return:
            True, None, "CONFIGURATION_OVERRIDE_INVALID"
        """

        channel = normalize_channel(channel)

        variable_name = _OVERRIDE_ENV_BY_CHANNEL[channel]
        raw_value = self._environment.get(variable_name)

        # Variable does not exist.
        if raw_value is None:
            return False, None, ""

        # Only strings are accepted.
        if not isinstance(raw_value, str):
            logger.warning(
                "communication_config_override_invalid "
                "reason=non_string_value channel=%s",
                channel,
            )
            return (
                True,
                None,
                "CONFIGURATION_OVERRIDE_INVALID",
            )

        # Check the original value before trusting it.
        if len(raw_value) > _OVERRIDE_MAX_LENGTH:
            logger.warning(
                "communication_config_override_invalid "
                "reason=oversized channel=%s",
                channel,
            )
            return (
                True,
                None,
                "CONFIGURATION_OVERRIDE_INVALID",
            )

        if not raw_value.isprintable():
            logger.warning(
                "communication_config_override_invalid "
                "reason=control_character channel=%s",
                channel,
            )
            return (
                True,
                None,
                "CONFIGURATION_OVERRIDE_INVALID",
            )

        value = raw_value.strip().upper()

        # No active override.
        if value in {"", "INHERIT"}:
            return False, None, ""

        # Most restrictive override.
        if value == "DISABLED":
            return (
                True,
                CommunicationChannelState.DISABLED,
                "ENV_OVERRIDE_DISABLED",
            )

        # Emergency messages only.
        if value == "EMERGENCY_ONLY":
            return (
                True,
                CommunicationChannelState.EMERGENCY_ONLY,
                "",
            )

        # ENABLED, TRUE, FALSE, UNKNOWN and all other
        # unexpected values fail closed.
        logger.warning(
            "communication_config_override_invalid "
            "reason=invalid_value channel=%s",
            channel,
        )

        return (
            True,
            None,
            "CONFIGURATION_OVERRIDE_INVALID",
        )
    # ------------------------------------------------------------------
    # Private: ORM → response conversion
    # ------------------------------------------------------------------

    def _to_response(self, config) -> CommunicationConfigurationResponse:
        return CommunicationConfigurationResponse(
            channel=config.channel,
            state=CommunicationChannelState(config.state),
            revision=config.revision,
            updated_at=config.updated_at,
            updated_by=config.updated_by,
        )

    def get_template_catalog(self) -> dict[str, Any]:
        """Return reusable validated template identifiers, variables, and channel constraints."""
        return get_notification_template_catalog()

    def validate_template_constraints(
        self,
        *,
        template_id: str,
        channel: str,
        title: str | None = None,
        body: str = "",
        subject: str | None = None,
        variables: Mapping[str, Any] | None = None,
        tenant_id: str | None = None,
        category: CommunicationMessageCategory = CommunicationMessageCategory.STANDARD,
    ) -> dict[str, Any]:
        """
        Validate a template ID, its variables, channel constraints, and existing
        system-wide communication configuration (for SMS/EMAIL).
        """
        spec = resolve_template_specification(template_id)
        norm_channel = normalize_template_channel(channel)
        if norm_channel not in spec["channels"]:
            raise ValueError(
                f"Template '{spec['template_id']}' does not support channel '{norm_channel}'."
            )

        delivery_decision = None
        if norm_channel.upper() in {"SMS", "EMAIL"}:
            delivery_decision = self.evaluate_delivery(
                norm_channel.upper(),
                category,
            )
            if not delivery_decision.allowed:
                raise ValueError(
                    f"Communication channel '{norm_channel}' disabled: "
                    f"{delivery_decision.reason_code}"
                )

        if variables is not None:
            validate_template_variables(variables, tenant_id=tenant_id)

        content_result = validate_rendered_content_constraints(
            channel=norm_channel,
            title=title,
            body=body,
            subject=subject,
        )
        return {
            "status": "ENABLED",
            "template_source": "validated_templates",
            "template_id": spec["template_id"],
            "recipient_role": spec["recipient_role"],
            "channel": norm_channel,
            "channel_allowed": True if delivery_decision is None else delivery_decision.allowed,
            "delivery_reason_code": (
                delivery_decision.reason_code if delivery_decision is not None else "CHANNEL_ENABLED"
            ),
            **content_result,
        }


# ---------------------------------------------------------------------------
# Validated Notification Template Catalog & Constraints
# ---------------------------------------------------------------------------

DEFAULT_NOTIFICATION_TEMPLATE_CONFIG: dict[str, str] = {
    "status": "ENABLED",
    "template_source": "validated_templates",
}

SUPPORTED_NOTIFICATION_TEMPLATE_VARIABLES: frozenset[str] = frozenset(
    {
        "customer_name",
        "technician_name",
        "job_id",
        "job_title",
        "job_location",
        "eta",
        "reason",
        "status",
        "company_name",
        "support_contact",
        "locale",
    }
)

VALIDATED_NOTIFICATION_TEMPLATE_SPECS: dict[str, dict[str, Any]] = {
    "customer.job_created": {
        "template_id": "customer.job_created",
        "recipient_role": "customer",
        "notification_type": "created",
        "channels": ("sms", "email", "in_app"),
        "required_variables": ("customer_name", "job_title"),
        "optional_variables": ("job_id", "eta", "company_name"),
    },
    "customer.job_assigned": {
        "template_id": "customer.job_assigned",
        "recipient_role": "customer",
        "notification_type": "assigned",
        "channels": ("sms", "email", "push", "in_app"),
        "required_variables": ("customer_name", "technician_name", "job_title"),
        "optional_variables": ("eta", "job_id", "company_name"),
    },
    "customer.technician_en_route": {
        "template_id": "customer.technician_en_route",
        "recipient_role": "customer",
        "notification_type": "enroute",
        "channels": ("sms", "email", "push", "in_app"),
        "required_variables": ("customer_name", "technician_name"),
        "optional_variables": ("eta", "job_title", "job_id"),
    },
    "customer.technician_on_site": {
        "template_id": "customer.technician_on_site",
        "recipient_role": "customer",
        "notification_type": "onsite",
        "channels": ("sms", "email", "push", "in_app"),
        "required_variables": ("customer_name", "technician_name", "job_title"),
        "optional_variables": ("job_id",),
    },
    "customer.job_completed": {
        "template_id": "customer.job_completed",
        "recipient_role": "customer",
        "notification_type": "completed",
        "channels": ("sms", "email", "push", "in_app"),
        "required_variables": ("customer_name", "job_title"),
        "optional_variables": ("technician_name", "job_id"),
    },
    "customer.job_cancelled": {
        "template_id": "customer.job_cancelled",
        "recipient_role": "customer",
        "notification_type": "cancelled",
        "channels": ("sms", "email", "push", "in_app"),
        "required_variables": ("customer_name", "job_title"),
        "optional_variables": ("reason", "job_id"),
    },
    "technician.job_assigned": {
        "template_id": "technician.job_assigned",
        "recipient_role": "technician",
        "notification_type": "assigned",
        "channels": ("push", "sms", "email", "in_app"),
        "required_variables": ("technician_name", "job_title", "job_location"),
        "optional_variables": ("eta", "job_id"),
    },
    "technician.job_en_route": {
        "template_id": "technician.job_en_route",
        "recipient_role": "technician",
        "notification_type": "enroute",
        "channels": ("push", "sms", "in_app"),
        "required_variables": ("technician_name", "job_title", "job_location"),
        "optional_variables": ("eta", "job_id"),
    },
    "technician.job_on_site": {
        "template_id": "technician.job_on_site",
        "recipient_role": "technician",
        "notification_type": "onsite",
        "channels": ("push", "in_app"),
        "required_variables": ("technician_name", "job_title"),
        "optional_variables": ("job_location", "job_id"),
    },
    "technician.job_completed": {
        "template_id": "technician.job_completed",
        "recipient_role": "technician",
        "notification_type": "completed",
        "channels": ("push", "email", "in_app"),
        "required_variables": ("technician_name", "job_title"),
        "optional_variables": ("job_id",),
    },
    "technician.job_cancelled": {
        "template_id": "technician.job_cancelled",
        "recipient_role": "technician",
        "notification_type": "cancelled",
        "channels": ("push", "sms", "email", "in_app"),
        "required_variables": ("technician_name", "job_title"),
        "optional_variables": ("reason", "job_id"),
    },
}

TEMPLATE_IDENTIFIER_ALIASES: dict[str, str] = {
    "created": "customer.job_created",
    "job_created": "customer.job_created",
    "assigned": "customer.job_assigned",
    "job_assigned": "customer.job_assigned",
    "enroute": "customer.technician_en_route",
    "en_route": "customer.technician_en_route",
    "technician_en_route": "customer.technician_en_route",
    "onsite": "customer.technician_on_site",
    "on_site": "customer.technician_on_site",
    "technician_on_site": "customer.technician_on_site",
    "completed": "customer.job_completed",
    "job_completed": "customer.job_completed",
    "cancelled": "customer.job_cancelled",
    "job_cancelled": "customer.job_cancelled",
    "technician_job_assigned": "technician.job_assigned",
    "technician.enroute": "technician.job_en_route",
    "technician.onsite": "technician.job_on_site",
    "technician.completed": "technician.job_completed",
    "technician.cancelled": "technician.job_cancelled",
}

CHANNEL_TEMPLATE_CONSTRAINTS: dict[str, dict[str, Any]] = {
    "sms": {
        "max_body_length": 160,
        "max_unicode_body_length": 70,
        "max_title_length": None,
        "format": "text",
    },
    "push": {
        "max_title_length": 50,
        "max_body_length": 160,
        "format": "text",
    },
    "email": {
        "max_subject_length": 78,
        "max_body_length": 10000,
        "format": "html",
    },
    "in_app": {
        "max_title_length": 100,
        "max_body_length": 1000,
        "format": "text",
    },
}

_DISALLOWED_TEMPLATE_VAR_RE = re.compile(
    r"(?i)(?:__|secret|password|passwd|token|api[_-]?key|credential|private[_-]?key|jwt|bearer|dsn|connection[_-]?string|cross[_-]?tenant)"
)
_SECRET_VALUE_LEAK_RE = re.compile(
    r"(?:SG\.[A-Za-z0-9._-]{4,}|(?:AC|SK)[0-9a-fA-F]{16,32}|\bBearer\s+\S{6,}|AIza[0-9A-Za-z_-]{10,}|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----)"
)
_UNRENDERED_PLACEHOLDER_RE = re.compile(r"\{\{[^}]*\}\}|\{%[^%]*%\}")


def normalize_template_channel(channel: str | None) -> str:
    """Normalize notification template channels across router and API shapes."""
    if not channel or not isinstance(channel, str):
        raise ValueError("Template channel must not be empty.")
    norm = channel.strip().lower()
    if norm in {"inapp", "portal"}:
        norm = "in_app"
    if norm not in CHANNEL_TEMPLATE_CONSTRAINTS:
        raise ValueError(f"Unsupported notification template channel: {channel}")
    return norm


def resolve_template_specification(template_id: str | None) -> dict[str, Any]:
    """Resolve and validate a reusable customer or technician template identifier."""
    if not template_id or not isinstance(template_id, str):
        raise ValueError("template_id must not be empty.")
    clean = template_id.strip().lower()
    canonical_id = TEMPLATE_IDENTIFIER_ALIASES.get(clean, clean)
    spec = VALIDATED_NOTIFICATION_TEMPLATE_SPECS.get(canonical_id)
    if spec is None:
        raise ValueError(f"Unknown or unsupported notification template_id: {template_id}")
    return {
        **spec,
        "channels": list(spec["channels"]),
        "required_variables": list(spec["required_variables"]),
        "optional_variables": list(spec["optional_variables"]),
    }


def validate_template_variables(
    variables: Mapping[str, Any] | Iterable[str],
    *,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """
    Validate declared or supplied template variables against the FieldOps
    notification variable allowlist, blocking secret keys and cross-tenant leaks.
    """
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None

    if isinstance(variables, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, raw_val in variables.items():
            key = str(raw_key or "").strip()
            if not key:
                raise ValueError("Template variable name must not be empty.")
            if _DISALLOWED_TEMPLATE_VAR_RE.search(key):
                raise ValueError(f"Disallowed or sensitive template variable: {key}")
            if key == "tenant_id":
                val_tenant = str(raw_val or "").strip()
                if norm_tenant and val_tenant and val_tenant != norm_tenant:
                    raise ValueError("Cross-tenant variable reference is forbidden.")
                raise ValueError("Unsupported template variable: tenant_id")
            if key not in SUPPORTED_NOTIFICATION_TEMPLATE_VARIABLES:
                raise ValueError(f"Unsupported template variable: {key}")

            if raw_val is not None and not isinstance(raw_val, (str, int, float, bool)):
                raise ValueError(f"Unsupported value type for template variable: {key}")

            val_str = str(raw_val) if raw_val is not None else ""
            if _SECRET_VALUE_LEAK_RE.search(val_str):
                raise ValueError(f"Template variable '{key}' contains forbidden secret material.")
            if _UNRENDERED_PLACEHOLDER_RE.search(val_str):
                raise ValueError(f"Template variable '{key}' contains forbidden template syntax.")
            sanitized[key] = raw_val
        return sanitized

    validated_names: list[str] = []
    for raw_name in variables:
        key = str(raw_name or "").strip()
        if not key:
            raise ValueError("Template variable name must not be empty.")
        if _DISALLOWED_TEMPLATE_VAR_RE.search(key):
            raise ValueError(f"Disallowed or sensitive template variable: {key}")
        if key not in SUPPORTED_NOTIFICATION_TEMPLATE_VARIABLES:
            raise ValueError(f"Unsupported template variable: {key}")
        validated_names.append(key)
    return {"variables": validated_names}


def validate_rendered_content_constraints(
    *,
    channel: str,
    title: str | None = None,
    body: str,
    subject: str | None = None,
) -> dict[str, Any]:
    """
    Validate rendered template content before provider delivery, enforcing
    channel-specific length limits, no unrendered Jinja markers, and no secret leaks.
    """
    norm_channel = normalize_template_channel(channel)
    constraints = CHANNEL_TEMPLATE_CONSTRAINTS[norm_channel]

    if not isinstance(body, str) or not body.strip():
        raise ValueError("Rendered template body must not be empty.")

    if _UNRENDERED_PLACEHOLDER_RE.search(body):
        raise ValueError("Rendered template body contains unrendered placeholders.")
    if _SECRET_VALUE_LEAK_RE.search(body):
        raise ValueError("Rendered template body contains forbidden secret material.")

    resolved_title = subject if subject is not None else title
    if resolved_title is not None:
        if not isinstance(resolved_title, str):
            raise ValueError("Rendered template title/subject must be a string.")
        if _UNRENDERED_PLACEHOLDER_RE.search(resolved_title):
            raise ValueError("Rendered template title/subject contains unrendered placeholders.")
        if _SECRET_VALUE_LEAK_RE.search(resolved_title):
            raise ValueError("Rendered template title/subject contains forbidden secret material.")

    violations: list[str] = []
    body_len = len(body)
    char_limit = constraints.get("max_body_length")

    if norm_channel == "sms":
        try:
            from app.services.ai.guardrails.length_validator import LengthValidator
            effective_len = LengthValidator.sms_length(body)
            effective_limit = LengthValidator.sms_limit(body)
        except Exception:
            effective_len = body_len
            effective_limit = int(char_limit or 160)
        body_len = effective_len
        char_limit = effective_limit
        if effective_len > effective_limit:
            violations.append(
                f"SMS body length {effective_len} exceeds limit {effective_limit}."
            )

    elif norm_channel == "push":
        max_title = int(constraints["max_title_length"])
        max_body = int(constraints["max_body_length"])
        if not resolved_title or not resolved_title.strip():
            violations.append("Push title must not be empty.")
        elif len(resolved_title) > max_title:
            violations.append(
                f"Push title length {len(resolved_title)} exceeds limit {max_title}."
            )
        if body_len > max_body:
            violations.append(
                f"Push body length {body_len} exceeds limit {max_body}."
            )

    elif norm_channel == "email":
        max_subject = int(constraints["max_subject_length"])
        max_body = int(constraints["max_body_length"])
        if not resolved_title or not resolved_title.strip():
            violations.append("Email subject must not be empty.")
        elif len(resolved_title) > max_subject:
            violations.append(
                f"Email subject length {len(resolved_title)} exceeds limit {max_subject}."
            )
        if body_len > max_body:
            violations.append(
                f"Email body length {body_len} exceeds limit {max_body}."
            )

    elif norm_channel == "in_app":
        max_title = int(constraints["max_title_length"])
        max_body = int(constraints["max_body_length"])
        if resolved_title is not None and len(resolved_title) > max_title:
            violations.append(
                f"In-app title length {len(resolved_title)} exceeds limit {max_title}."
            )
        if body_len > max_body:
            violations.append(
                f"In-app body length {body_len} exceeds limit {max_body}."
            )

    if violations:
        raise ValueError("; ".join(violations))

    return {
        "valid": True,
        "channel": norm_channel,
        "character_count": body_len,
        "character_limit": char_limit,
        "title_length": len(resolved_title) if resolved_title is not None else 0,
        "within_limit": True,
    }


def get_notification_template_catalog() -> dict[str, Any]:
    """Return the validated template catalog, supported variables, and channel limits."""
    return {
        "status": "ENABLED",
        "template_source": "validated_templates",
        "templates": {
            tid: {
                "template_id": spec["template_id"],
                "recipient_role": spec["recipient_role"],
                "notification_type": spec["notification_type"],
                "channels": list(spec["channels"]),
                "required_variables": list(spec["required_variables"]),
                "optional_variables": list(spec["optional_variables"]),
            }
            for tid, spec in VALIDATED_NOTIFICATION_TEMPLATE_SPECS.items()
        },
        "supported_variables": sorted(SUPPORTED_NOTIFICATION_TEMPLATE_VARIABLES),
        "channel_constraints": {
            ch: dict(cfg) for ch, cfg in CHANNEL_TEMPLATE_CONSTRAINTS.items()
        },
        "default_contract": dict(DEFAULT_NOTIFICATION_TEMPLATE_CONFIG),
    }

