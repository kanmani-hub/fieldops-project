from typing import Optional

from sqlalchemy.exc import IntegrityError

from app.models import CustomerProfile, CustomerPreferenceAudit
from app.services.ai.FieldOpsAI.repositories.customer_profile_repository import (
    CustomerProfileRepository,
)
from app.services.ai.FieldOpsAI.schemas.customer_profile import (
    CustomerPreferenceUpdate,
    CustomerPreferenceResponse,
    CustomerPreferenceDecision,
)
from app.services.ai.FieldOpsAI.services.prompt_locale_service import (
    normalize_locale,
    InvalidLocaleError,
)


class CustomerPreferenceError(Exception):
    pass


class InvalidCustomerIdentifierError(CustomerPreferenceError):
    pass


class CustomerPreferenceConflictError(CustomerPreferenceError):
    pass


class CustomerPreferencePersistenceError(CustomerPreferenceError):
    pass


class CustomerPreferenceValidationError(CustomerPreferenceError):
    pass


SUPPORTED_CUSTOMER_CHANNELS: tuple[str, ...] = ("SMS", "EMAIL", "PUSH", "PORTAL")

CUSTOMER_PREFERENCE_STATE_FIELDS: tuple[str, ...] = (
    "sms_enabled",
    "email_enabled",
    "push_enabled",
    "portal_enabled",
    "daily_engagement_enabled",
    "preferred_locale",
    "timezone",
    "quiet_hours_start",
    "quiet_hours_end",
)

MANDATORY_OPERATIONAL_NOTIFICATION_TYPES: frozenset[str] = frozenset(
    {
        "safety_alert",
        "safety_critical",
        "mandatory_operational",
        "account_security",
        "emergency_cancellation",
        "job_safety_alert",
    }
)

MANDATORY_OPERATIONAL_CHANNEL = "PORTAL"

DEFAULT_CUSTOMER_PREFERENCES_CONFIG: dict[str, str] = {
    "status": "CONFIGURED",
    "recipient_type": "customer",
}


class CustomerPreferenceService:
    def __init__(self, repository: CustomerProfileRepository):
        self.repository = repository

    def _validate_identifier(
        self,
        identifier: str,
        field_name: str,
        max_length: int,
    ) -> str:
        if not isinstance(identifier, str):
            raise InvalidCustomerIdentifierError(
                f"{field_name} must be a string"
            )

        if any(c in identifier for c in ("\\x00", "\\n", "\\r", "..", "/", "\\\\")):
            raise InvalidCustomerIdentifierError(
                f"Invalid characters in {field_name}"
            )

        stripped = identifier.strip()
        if not stripped:
            raise InvalidCustomerIdentifierError(
                f"{field_name} cannot be blank"
            )

        if len(stripped) > max_length:
            raise InvalidCustomerIdentifierError(
                f"{field_name} cannot exceed {max_length} characters"
            )

        return stripped

    def _validate_tenant_id(self, tenant_id: Optional[str]) -> Optional[str]:
        # Independent customers have no tenant. Do not convert None to "None".
        if tenant_id is None:
            return None
        return self._validate_identifier(tenant_id, "tenant_id", 50)

    def _response_from_profile(
        self,
        profile: CustomerProfile,
    ) -> CustomerPreferenceResponse:
        return CustomerPreferenceResponse(
            profile_id=profile.id,
            tenant_id=profile.tenant_id,
            customer_id=profile.customer_id,
            sms_enabled=profile.sms_enabled,
            email_enabled=profile.email_enabled,
            push_enabled=profile.push_enabled,
            portal_enabled=profile.portal_enabled,
            preferred_locale=profile.preferred_locale,
            daily_engagement_enabled=profile.daily_engagement_enabled,
            timezone=profile.timezone,
            quiet_hours_start=profile.quiet_hours_start,
            quiet_hours_end=profile.quiet_hours_end,
            revision=profile.revision,
            source="PROFILE",
            updated_at=profile.updated_at,
            updated_by=profile.updated_by,
        )

    def get_preferences(
        self,
        tenant_id: Optional[str],
        customer_id: str,
    ) -> CustomerPreferenceResponse:
        t_id = self._validate_tenant_id(tenant_id)
        c_id = self._validate_identifier(customer_id, "customer_id", 50)

        profile = self.repository.get_by_customer(t_id, c_id)

        if not profile:
            return CustomerPreferenceResponse(
                profile_id=None,
                tenant_id=t_id,
                customer_id=c_id,
                sms_enabled=True,
                email_enabled=True,
                push_enabled=False,
                portal_enabled=True,
                preferred_locale="en",
                daily_engagement_enabled=False,
                timezone="UTC",
                quiet_hours_start="21:00",
                quiet_hours_end="08:00",
                revision=0,
                source="COMPATIBILITY_DEFAULT",
                updated_at=None,
                updated_by=None,
            )

        return self._response_from_profile(profile)

    def update_preferences(
        self,
        tenant_id: Optional[str],
        customer_id: str,
        payload: CustomerPreferenceUpdate,
        actor_id: str,
        actor_source: str,
        correlation_id: Optional[str] = None,
    ) -> CustomerPreferenceResponse:
        t_id = self._validate_tenant_id(tenant_id)
        c_id = self._validate_identifier(customer_id, "customer_id", 50)
        a_id = self._validate_identifier(actor_id, "actor_id", 100)

        c_corr_id = None
        if correlation_id is not None:
            c_corr_id = self._validate_identifier(
                correlation_id,
                "correlation_id",
                100,
            )

        if actor_source not in ("CUSTOMER", "ADMIN", "SYSTEM"):
            raise CustomerPreferenceValidationError("Invalid actor source")

        try:
            profile = self.repository.get_by_customer(
                t_id,
                c_id,
                for_update=True,
            )

            is_new = False
            previous_revision = 0

            if not profile:
                is_new = True
                profile = CustomerProfile(
                    tenant_id=t_id,
                    customer_id=c_id,
                    sms_enabled=True,
                    email_enabled=True,
                    push_enabled=False,
                    portal_enabled=True,
                    preferred_locale="en",
                    daily_engagement_enabled=False,
                    timezone="UTC",
                    quiet_hours_start="21:00",
                    quiet_hours_end="08:00",
                    revision=1,
                    updated_by=a_id,
                )
                self.repository.add_profile(profile)
            else:
                previous_revision = profile.revision

            changed_fields = {}
            updates = payload.model_dump(exclude_unset=True)

            for field, value in updates.items():
                if field == "preferred_locale":
                    try:
                        value = normalize_locale(value)
                    except InvalidLocaleError as exc:
                        raise CustomerPreferenceValidationError(
                            str(exc)
                        ) from exc

                old_val = getattr(profile, field)
                if old_val != value or is_new:
                    changed_fields[field] = {
                        "old": old_val,
                        "new": value,
                    }
                    setattr(profile, field, value)

            if not changed_fields and not is_new:
                response = self._response_from_profile(profile)
                self.repository.db.commit()
                return response

            if not is_new:
                profile.revision += 1
                profile.updated_by = a_id

            audit = CustomerPreferenceAudit(
                customer_profile_id=profile.id,
                tenant_id=t_id,
                previous_revision=previous_revision,
                new_revision=profile.revision,
                changed_fields=changed_fields,
                actor_id=a_id,
                actor_source=actor_source,
                correlation_id=c_corr_id,
            )
            self.repository.add_audit(audit)

            self.repository.db.flush()
            self.repository.db.refresh(profile)

            response = self._response_from_profile(profile)
            self.repository.db.commit()
            return response

        except IntegrityError as exc:
            self.repository.db.rollback()
            raise CustomerPreferenceConflictError(
                "Duplicate profile creation or constraint violation"
            ) from exc
        except CustomerPreferenceError:
            self.repository.db.rollback()
            raise
        except Exception as exc:
            self.repository.db.rollback()
            raise CustomerPreferencePersistenceError(
                "Failed to persist customer preferences"
            ) from exc

    def evaluate_channel(
        self,
        tenant_id: Optional[str],
        customer_id: str,
        channel: str,
    ) -> CustomerPreferenceDecision:
        t_id = self._validate_tenant_id(tenant_id)
        c_id = self._validate_identifier(customer_id, "customer_id", 50)

        norm_channel = str(channel or "").strip().upper()
        if norm_channel == "IN_APP":
            norm_channel = "PORTAL"

        if norm_channel not in SUPPORTED_CUSTOMER_CHANNELS:
            raise CustomerPreferenceValidationError(
                f"Invalid channel: {channel}"
            )

        channel_attr = f"{norm_channel.lower()}_enabled"
        profile = self.repository.get_by_customer(t_id, c_id)

        if not profile:
            allowed = norm_channel != "PUSH"
            return CustomerPreferenceDecision(
                allowed=allowed,
                channel=norm_channel,  # type: ignore
                reason_code=(
                    "CUSTOMER_COMPATIBILITY_DEFAULT_ALLOWED"
                    if allowed
                    else "CUSTOMER_COMPATIBILITY_DEFAULT_BLOCKED"
                ),
                source="COMPATIBILITY_DEFAULT",
                revision=0,
            )

        allowed = getattr(profile, channel_attr)

        return CustomerPreferenceDecision(
            allowed=allowed,
            channel=norm_channel,  # type: ignore
            reason_code=(
                "CUSTOMER_PREFERENCE_ENABLED"
                if allowed
                else "CUSTOMER_PREFERENCE_DISABLED"
            ),
            source="PROFILE",
            revision=profile.revision,
        )

    @staticmethod
    def is_mandatory_operational_message(
        *,
        notification_type: Optional[str] = None,
        mandatory: bool = False,
    ) -> bool:
        """Return True if communication is mandatory/safety-critical and must not be silently dropped."""
        if mandatory:
            return True
        if notification_type and str(notification_type).strip().lower() in MANDATORY_OPERATIONAL_NOTIFICATION_TYPES:
            return True
        return False

    def evaluate_channel_for_communication(
        self,
        tenant_id: Optional[str],
        customer_id: str,
        channel: str,
        *,
        notification_type: Optional[str] = None,
        mandatory: bool = False,
    ) -> CustomerPreferenceDecision:
        """
        Evaluate channel eligibility respecting optional communication preferences
        without bypassing explicit mandatory/safety-critical operational messages.
        """
        decision = self.evaluate_channel(tenant_id, customer_id, channel)
        if not decision.allowed and self.is_mandatory_operational_message(
            notification_type=notification_type,
            mandatory=mandatory,
        ):
            return CustomerPreferenceDecision(
                allowed=True,
                channel=decision.channel,
                reason_code="MANDATORY_OPERATIONAL_OVERRIDE",
                source=decision.source,
                revision=decision.revision,
            )
        return decision

    def get_eligible_channels(
        self,
        tenant_id: Optional[str],
        customer_id: str,
        *,
        notification_type: Optional[str] = None,
        mandatory: bool = False,
    ) -> dict:
        """Read customer preferences and return eligible channels before outbound delivery."""
        prefs = self.get_preferences(tenant_id, customer_id)
        is_mandatory = self.is_mandatory_operational_message(
            notification_type=notification_type,
            mandatory=mandatory,
        )
        decisions: dict[str, CustomerPreferenceDecision] = {}
        eligible_channels: list[str] = []
        optional_channels: list[str] = []
        for ch in SUPPORTED_CUSTOMER_CHANNELS:
            opt_dec = self.evaluate_channel(tenant_id, customer_id, ch)
            if opt_dec.allowed:
                optional_channels.append(ch)
            eff_dec = self.evaluate_channel_for_communication(
                tenant_id,
                customer_id,
                ch,
                notification_type=notification_type,
                mandatory=is_mandatory,
            )
            decisions[ch] = eff_dec
            if eff_dec.allowed:
                eligible_channels.append(ch)

        return {
            "tenant_id": prefs.tenant_id,
            "customer_id": prefs.customer_id,
            "recipient_type": "customer",
            "source": prefs.source,
            "revision": prefs.revision,
            "preferred_locale": prefs.preferred_locale,
            "daily_engagement_enabled": prefs.daily_engagement_enabled,
            "mandatory_operational": is_mandatory,
            "mandatory_channel": MANDATORY_OPERATIONAL_CHANNEL,
            "optional_eligible_channels": optional_channels,
            "eligible_channels": eligible_channels,
            "channel_states": {
                ch: {
                    "allowed": dec.allowed,
                    "reason_code": dec.reason_code,
                    "source": dec.source,
                }
                for ch, dec in decisions.items()
            },
        }
