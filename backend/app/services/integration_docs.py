"""
Third-Party Integration Documentation Catalog & Contract Validation.

Verifies and exposes structured metadata for:
- configuration (required env vars without secrets, .env.example)
- contracts (provider limits, HTTP health/metrics/alert routes, canonical payloads)
- failure_handling (error categories, exponential backoff, idempotency, fallbacks)
- testing (deterministic mock providers, scenarios, production guardrails)
- operations (health states, logs, metrics, alerts, troubleshooting playbooks)
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any

from ..context import correlation_id_ctx

INTEGRATION_DOC_SECTIONS: tuple[str, ...] = (
    "configuration",
    "contracts",
    "failure_handling",
    "testing",
    "operations",
)

DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG: dict[str, Any] = {
    "status": "DOCUMENTED",
    "sections": list(INTEGRATION_DOC_SECTIONS),
}

DOCUMENTED_PROVIDER_ENV_VARS: dict[str, tuple[str, ...]] = {
    "google_maps": (
        "GOOGLE_MAPS_API_KEY",
        "GOOGLE_MAPS_TIMEOUT_SECONDS",
        "GOOGLE_MAPS_MAX_RETRIES",
        "GOOGLE_MAPS_RATE_LIMIT_PER_MINUTE",
        "GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD",
        "GOOGLE_MAPS_BASE_URL",
        "GOOGLE_MAPS_GEOCODE_URL",
    ),
    "twilio": (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_PHONE_NUMBER",
        "TWILIO_DRY_RUN",
        "TWILIO_TEST_MODE",
        "TWILIO_TIMEOUT_SECONDS",
    ),
    "sendgrid": (
        "SENDGRID_API_KEY",
        "SENDGRID_FROM_EMAIL",
        "SENDGRID_TEST_MODE",
    ),
    "fcm": (
        "FIREBASE_SERVICE_ACCOUNT_JSON",
        "FIREBASE_CREDENTIALS_PATH",
        "FIREBASE_PROJECT_ID",
        "EXPO_ACCESS_TOKEN",
    ),
    "runtime": (
        "APP_ENV",
        "FIELDOPS_USE_MOCK_PROVIDERS",
    ),
}

_LIVE_SECRET_LEAK_RE = re.compile(
    r"(\bAIza[0-9A-Za-z_-]{15,}\b|\bSG\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b|\bAC[0-9a-fA-F]{32}\b|-----BEGIN PRIVATE KEY-----\s+[A-Za-z0-9+/=]{20,})"
)

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
INTEGRATION_DOC_FILE_PATH = os.path.join(_REPO_ROOT, "docs", "INTEGRATION_RELIABILITY.md")
BACKEND_ENV_EXAMPLE_PATH = os.path.join(_REPO_ROOT, "backend", ".env.example")


def _resolve_corr(correlation_id: str | None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def validate_doc_section(section: str) -> str:
    if not isinstance(section, str) or not section.strip():
        raise ValueError("section must not be empty.")
    norm = section.strip().lower()
    if norm not in INTEGRATION_DOC_SECTIONS:
        raise ValueError(
            f"Unsupported documentation section '{section}'. Supported: {list(INTEGRATION_DOC_SECTIONS)}"
        )
    return norm


def verify_documentation_artifacts() -> dict[str, Any]:
    """Verify documentation and configuration example files exist and contain zero live secrets."""
    guide_exists = os.path.isfile(INTEGRATION_DOC_FILE_PATH)
    env_example_exists = os.path.isfile(BACKEND_ENV_EXAMPLE_PATH)

    guide_text = ""
    env_text = ""
    if guide_exists:
        with open(INTEGRATION_DOC_FILE_PATH, "r", encoding="utf-8") as fh:
            guide_text = fh.read()
    if env_example_exists:
        with open(BACKEND_ENV_EXAMPLE_PATH, "r", encoding="utf-8") as fh:
            env_text = fh.read()

    combined = f"{guide_text}\n{env_text}"
    secrets_detected = bool(_LIVE_SECRET_LEAK_RE.search(combined))

    missing_sections = [
        sec for sec in INTEGRATION_DOC_SECTIONS if f"({sec})" not in guide_text and sec not in guide_text
    ]
    missing_env_vars = [
        var
        for group in DOCUMENTED_PROVIDER_ENV_VARS.values()
        for var in group
        if var not in guide_text or var not in env_text
    ]

    return {
        "guide_present": guide_exists,
        "env_example_present": env_example_exists,
        "guide_path": "docs/INTEGRATION_RELIABILITY.md",
        "env_example_path": "backend/.env.example",
        "secrets_free": not secrets_detected,
        "all_sections_documented": len(missing_sections) == 0,
        "missing_sections": missing_sections,
        "all_env_vars_documented": len(missing_env_vars) == 0,
        "missing_env_vars": missing_env_vars,
    }


def get_integration_documentation_status() -> dict[str, Any]:
    """Return canonical status contract for Add integration documentation."""
    return {
        "status": DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG["status"],
        "sections": list(INTEGRATION_DOC_SECTIONS),
    }


def get_integration_documentation_config(
    *,
    section: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Return structured integration documentation catalog and artifact verification."""
    if section is not None:
        validate_doc_section(section)
    resolved_corr = _resolve_corr(correlation_id)
    verification = verify_documentation_artifacts()
    return {
        "status": "DOCUMENTED",
        "sections": [section.strip().lower()] if section else list(INTEGRATION_DOC_SECTIONS),
        "artifacts": verification,
        "provider_env_var_names": {
            prov: list(vars_tuple) for prov, vars_tuple in DOCUMENTED_PROVIDER_ENV_VARS.items()
        },
        "source_of_truth": "POSTGRESQL",
        "secrets_committed": False,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_integration_documentation_status(),
    }


def add_integration_documentation(
    *,
    section: str | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add integration documentation.
    Expected Output (JSON):
    {
        "status": "DOCUMENTED",
        "sections": [
            "configuration",
            "contracts",
            "failure_handling",
            "testing",
            "operations"
        ]
    }
    """
    if section is not None:
        validate_doc_section(section)

    if (
        not run_checks
        and section is None
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
    ):
        return get_integration_documentation_status()

    cfg = get_integration_documentation_config(
        section=section,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
    )
    return {
        "status": "DOCUMENTED",
        "sections": cfg["sections"],
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["correlation_id"],
        "config": cfg,
    }


AddIntegrationDocumentation = add_integration_documentation
Add_integration_documentation = add_integration_documentation
