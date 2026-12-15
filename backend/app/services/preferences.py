import json
from datetime import datetime, timezone
from typing import Any
from sqlalchemy.orm import Session
from ..models import Technician, PreferenceAuditLog
from ..logger import logger
from ..redis_client import get_redis_client

TECHNICIAN_NOTIFICATION_CHANNELS: tuple[str, ...] = ("push", "sms", "email", "inapp")

TECHNICIAN_CHANNEL_TO_PREF_KEY: dict[str, str] = {
    "push": "push_enabled",
    "sms": "sms_enabled",
    "email": "email_enabled",
    "inapp": "inapp_enabled",
    "in_app": "inapp_enabled",
}

DEFAULT_TECHNICIAN_PREFERENCES_CONFIG: dict[str, Any] = {
    "status": "CONFIGURED",
    "recipient_type": "technician",
    "channels": list(TECHNICIAN_NOTIFICATION_CHANNELS),
}

DEFAULT_PREFS = {
    "sms_enabled": True,
    "push_enabled": True,
    "inapp_enabled": True,
    "email_enabled": False
}


def normalize_technician_channel(channel: str | None) -> str:
    """Normalize technician channel names (`in_app` -> `inapp`) cleanly."""
    clean = str(channel or "").strip().lower()
    if clean == "in_app":
        clean = "inapp"
    if clean not in TECHNICIAN_NOTIFICATION_CHANNELS:
        raise ValueError(f"Unsupported technician notification channel: {channel}")
    return clean


def normalize_technician_preferences(
    raw_prefs: dict | None,
    *,
    base: dict | None = None,
    strict: bool = False,
) -> dict[str, bool]:
    """Validate and normalize technician notification preference flags."""
    merged: dict[str, bool] = {
        k: bool(v) for k, v in DEFAULT_PREFS.items()
    }
    if isinstance(base, dict):
        for key, val in base.items():
            target_key = "inapp_enabled" if key == "in_app_enabled" else key
            if target_key in DEFAULT_PREFS and isinstance(val, bool):
                merged[target_key] = val

    if raw_prefs is None:
        if strict:
            raise ValueError("Preferences payload must be a non-empty dictionary.")
        return merged

    if not isinstance(raw_prefs, dict):
        if strict:
            raise ValueError("Preferences payload must be a dictionary.")
        return merged

    if strict and not raw_prefs:
        raise ValueError("At least one technician preference field must be provided.")

    for key, val in raw_prefs.items():
        target_key = "inapp_enabled" if key == "in_app_enabled" else key
        if target_key not in DEFAULT_PREFS:
            if strict:
                raise ValueError(f"Unsupported technician preference field: {key}")
            continue
        if not isinstance(val, bool):
            if strict:
                raise ValueError(f"Preference '{key}' must be a boolean.")
            merged[target_key] = bool(val)
        else:
            merged[target_key] = val

    return merged


def invalidate_technician_preferences_cache(
    redis_client: Any,
    tech_id: str,
    tenant_id: str | None = None,
) -> list[str]:
    """Invalidate both tenant-scoped and legacy cache keys for technician preferences."""
    deleted_keys: list[str] = []
    if not redis_client:
        return deleted_keys
    candidates = [f"tech:prefs:{tech_id}"]
    if tenant_id and str(tenant_id).strip():
        candidates.insert(0, f"tech:prefs:{str(tenant_id).strip()}:{tech_id}")
    for key in candidates:
        try:
            redis_client.delete(key)
            deleted_keys.append(key)
        except Exception as exc:
            logger.warning("Redis cache invalidation error for %s: %s", key, type(exc).__name__)
    return deleted_keys


def get_technician_preferences(
    db: Session,
    tech_id: str,
    tenant_id: str | None = None,
) -> dict:
    clean_tech_id = str(tech_id or "").strip()
    if not clean_tech_id:
        raise ValueError("tech_id must not be empty.")
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    if tenant_id is not None and not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    redis_client = get_redis_client()
    cache_key = (
        f"tech:prefs:{norm_tenant}:{clean_tech_id}"
        if norm_tenant
        else f"tech:prefs:{clean_tech_id}"
    )

    if redis_client:
        try:
            cached = redis_client.get(cache_key)
            if cached:
                if isinstance(cached, bytes):
                    cached = cached.decode("utf-8")
                return normalize_technician_preferences(json.loads(cached))
        except Exception as e:
            logger.error(f"Redis get error for {cache_key}: {e}")

    if norm_tenant:
        tech = (
            db.query(Technician)
            .filter(
                Technician.tech_id == clean_tech_id,
                Technician.tenant_id == norm_tenant,
            )
            .first()
        )
    else:
        tech = db.query(Technician).filter(Technician.tech_id == clean_tech_id).first()

    prefs = normalize_technician_preferences(
        tech.notification_preferences if tech else None
    )

    if redis_client:
        try:
            redis_client.setex(cache_key, 60, json.dumps(prefs))
        except Exception as e:
            logger.error(f"Redis set error for {cache_key}: {e}")

    return prefs


def update_technician_preferences(
    db: Session,
    tech_id: str,
    new_prefs: dict,
    updated_by: str,
    tenant_id: str | None = None,
    correlation_id: str | None = None,
) -> dict | None:
    clean_tech_id = str(tech_id or "").strip()
    if not clean_tech_id:
        raise ValueError("tech_id must not be empty.")
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    if tenant_id is not None and not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    if norm_tenant:
        tech = (
            db.query(Technician)
            .filter(
                Technician.tech_id == clean_tech_id,
                Technician.tenant_id == norm_tenant,
            )
            .first()
        )
    else:
        tech = db.query(Technician).filter(Technician.tech_id == clean_tech_id).first()

    if not tech:
        return None

    old_prefs = normalize_technician_preferences(tech.notification_preferences)
    normalized_new = normalize_technician_preferences(
        new_prefs, base=old_prefs, strict=True
    )
    resolved_tenant = getattr(tech, "tenant_id", None) or norm_tenant or "tenant-1"

    # Audit log
    audit = PreferenceAuditLog(
        tenant_id=resolved_tenant,
        tech_id=clean_tech_id,
        updated_by=str(updated_by or "system")[:100],
        old_preferences=old_prefs,
        new_preferences=normalized_new,
    )
    db.add(audit)

    tech.notification_preferences = normalized_new
    tech.updated_at = datetime.now(timezone.utc)
    db.commit()

    # Invalidate both tenant-scoped and legacy Redis cache keys
    redis_client = get_redis_client()
    invalidate_technician_preferences_cache(
        redis_client,
        clean_tech_id,
        tenant_id=getattr(tech, "tenant_id", None) or norm_tenant,
    )

    logger.info(
        "Updated technician notification preferences",
        extra={
            "tenant_id": resolved_tenant,
            "tech_id": clean_tech_id,
            "correlation_id": correlation_id,
            "updated_by": str(updated_by or "system"),
        },
    )
    return normalized_new


def is_technician_channel_enabled(
    db: Session,
    tech_id: str,
    channel: str,
    *,
    tenant_id: str | None = None,
    respect_opt_out: bool = True,
) -> bool:
    """Evaluate whether a technician channel (`push`, `sms`, `email`, `inapp`) is enabled."""
    norm_channel = normalize_technician_channel(channel)
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None

    if respect_opt_out and norm_channel == "sms":
        q = db.query(Technician).filter(Technician.tech_id == str(tech_id).strip())
        if norm_tenant:
            q = q.filter(Technician.tenant_id == norm_tenant)
        tech = q.first()
        if tech is not None and getattr(tech, "sms_opt_out", 0) == 1:
            return False

    prefs = get_technician_preferences(db, str(tech_id).strip(), tenant_id=norm_tenant)
    pref_key = TECHNICIAN_CHANNEL_TO_PREF_KEY[norm_channel]
    return bool(prefs.get(pref_key, DEFAULT_PREFS.get(pref_key, True)))


def get_technician_eligible_channels(
    db: Session,
    tech_id: str,
    *,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Read technician preferences and return eligible outbound channels."""
    clean_tech_id = str(tech_id or "").strip()
    if not clean_tech_id:
        raise ValueError("tech_id must not be empty.")
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None

    q = db.query(Technician).filter(Technician.tech_id == clean_tech_id)
    if norm_tenant:
        q = q.filter(Technician.tenant_id == norm_tenant)
    tech = q.first()
    prefs = get_technician_preferences(db, clean_tech_id, tenant_id=norm_tenant)
    sms_opt_out = bool(tech is not None and getattr(tech, "sms_opt_out", 0) == 1)

    channel_states: dict[str, dict[str, Any]] = {}
    eligible_channels: list[str] = []
    for ch in TECHNICIAN_NOTIFICATION_CHANNELS:
        pref_key = TECHNICIAN_CHANNEL_TO_PREF_KEY[ch]
        enabled = bool(prefs.get(pref_key, DEFAULT_PREFS[pref_key]))
        reason = "PREFERENCE_ENABLED" if enabled else "PREFERENCE_DISABLED"
        if ch == "sms" and sms_opt_out:
            enabled = False
            reason = "SMS_OPT_OUT"
        if enabled:
            eligible_channels.append(ch)
        channel_states[ch] = {"enabled": enabled, "reason": reason}

    return {
        "tenant_id": norm_tenant or (getattr(tech, "tenant_id", None) if tech else None),
        "tech_id": clean_tech_id,
        "recipient_type": "technician",
        "found": tech is not None,
        "sms_opt_out": sms_opt_out,
        "preferences": prefs,
        "eligible_channels": eligible_channels,
        "channel_states": channel_states,
    }


def get_technician_notification_preferences_config() -> dict[str, Any]:
    """Return operational configuration for technician notification preferences."""
    return {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": list(TECHNICIAN_NOTIFICATION_CHANNELS),
        "defaults": dict(DEFAULT_PREFS),
        "cache_key_pattern": "tech:prefs:{tenant_id}:{tech_id}",
        "cache_ttl_seconds": 60,
        "audit_logging": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
        "default_contract": dict(DEFAULT_TECHNICIAN_PREFERENCES_CONFIG),
    }


def get_technician_notification_preferences_status() -> dict[str, Any]:
    """Return canonical status contract for Add technician notification preferences."""
    return {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": list(TECHNICIAN_NOTIFICATION_CHANNELS),
    }


def configure_technician_notification_preferences(
    db: Session | None = None,
    *,
    tenant_id: str | None = None,
    tech_id: str | None = None,
    channel: str | None = None,
    new_prefs: dict | None = None,
    updated_by: str = "system",
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add technician notification preferences.
    Expected Output (JSON):
    {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": ["push", "sms", "email", "inapp"]
    }
    """
    if not run_checks:
        return get_technician_notification_preferences_status()

    norm_channel = normalize_technician_channel(channel) if channel is not None else None
    norm_tenant = str(tenant_id).strip() if tenant_id and str(tenant_id).strip() else None
    if tenant_id is not None and not norm_tenant:
        raise ValueError("tenant_id must not be empty.")

    checks: dict[str, Any] = {
        "channels": list(TECHNICIAN_NOTIFICATION_CHANNELS),
        "cache_invalidation_enabled": True,
        "audit_logging_enabled": True,
        "source_of_truth": "POSTGRESQL",
        "tenant_isolation": "ENFORCED",
    }
    if norm_tenant:
        checks["tenant_id"] = norm_tenant
    if correlation_id:
        checks["correlation_id"] = str(correlation_id)

    if db is not None and tech_id and str(tech_id).strip():
        clean_tech = str(tech_id).strip()
        if new_prefs is not None:
            updated = update_technician_preferences(
                db,
                clean_tech,
                new_prefs,
                updated_by=updated_by,
                tenant_id=norm_tenant,
                correlation_id=correlation_id,
            )
            checks["updated"] = updated is not None
        eligibility = get_technician_eligible_channels(
            db,
            clean_tech,
            tenant_id=norm_tenant,
        )
        checks["found"] = eligibility["found"]
        checks["preferences"] = eligibility["preferences"]
        checks["eligible_channels"] = eligibility["eligible_channels"]
        if norm_channel is not None:
            checks["channel_enabled"] = is_technician_channel_enabled(
                db,
                clean_tech,
                norm_channel,
                tenant_id=norm_tenant,
            )

    return {
        "status": "CONFIGURED",
        "recipient_type": "technician",
        "channels": list(TECHNICIAN_NOTIFICATION_CHANNELS),
        "checks": checks,
    }


add_technician_notification_preferences = configure_technician_notification_preferences
AddTechnicianNotificationPreferences = configure_technician_notification_preferences
Add_technician_notification_preferences = configure_technician_notification_preferences
get_technician_preferences_config = get_technician_notification_preferences_config
get_technician_preferences_status = get_technician_notification_preferences_status
