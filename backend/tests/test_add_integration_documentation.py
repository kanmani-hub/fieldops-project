import re
from pathlib import Path

import pytest

from app.services import fcm, google_maps_client, integration_docs, notification_services
from app.services.integration_docs import (
    BACKEND_ENV_EXAMPLE_PATH,
    DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG,
    DOCUMENTED_PROVIDER_ENV_VARS,
    INTEGRATION_DOC_FILE_PATH,
    INTEGRATION_DOC_SECTIONS,
    AddIntegrationDocumentation,
    Add_integration_documentation,
    add_integration_documentation,
    get_integration_documentation_config,
    get_integration_documentation_status,
    validate_doc_section,
    verify_documentation_artifacts,
)
from app.services.sms import twilio_service


def test_canonical_documentation_contract_and_reexports() -> None:
    assert DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG == {
        "status": "DOCUMENTED",
        "sections": [
            "configuration",
            "contracts",
            "failure_handling",
            "testing",
            "operations",
        ],
    }
    assert INTEGRATION_DOC_SECTIONS == (
        "configuration",
        "contracts",
        "failure_handling",
        "testing",
        "operations",
    )
    assert AddIntegrationDocumentation is add_integration_documentation
    assert Add_integration_documentation is add_integration_documentation

    expected_exports = (
        "DEFAULT_INTEGRATION_DOCUMENTATION_CONFIG",
        "INTEGRATION_DOC_SECTIONS",
        "AddIntegrationDocumentation",
        "Add_integration_documentation",
        "add_integration_documentation",
        "get_integration_documentation_config",
        "get_integration_documentation_status",
        "verify_documentation_artifacts",
    )
    for mod in (fcm, twilio_service, notification_services, google_maps_client):
        for symbol in expected_exports:
            assert hasattr(mod, symbol)
            assert getattr(mod, symbol) is getattr(integration_docs, symbol)


def test_documentation_artifacts_exist_cover_env_vars_and_are_secrets_free() -> None:
    guide_path = Path(INTEGRATION_DOC_FILE_PATH)
    env_example_path = Path(BACKEND_ENV_EXAMPLE_PATH)
    assert guide_path.is_file()
    assert env_example_path.is_file()

    verification = verify_documentation_artifacts()
    assert verification["guide_present"] is True
    assert verification["env_example_present"] is True
    assert verification["secrets_free"] is True
    assert verification["all_sections_documented"] is True
    assert verification["missing_sections"] == []
    assert verification["all_env_vars_documented"] is True
    assert verification["missing_env_vars"] == []

    guide_text = guide_path.read_text(encoding="utf-8")
    env_text = env_example_path.read_text(encoding="utf-8")
    combined_text = f"{guide_text}\n{env_text}"

    for provider_key in ("google_maps", "twilio", "sendgrid", "fcm", "runtime"):
        assert provider_key in DOCUMENTED_PROVIDER_ENV_VARS
        for env_var in DOCUMENTED_PROVIDER_ENV_VARS[provider_key]:
            assert env_var in guide_text
            assert env_var in env_text

    # Verify zero real provider secret patterns appear in docs or env template
    assert re.search(r"AIza[0-9A-Za-z_-]{20,}", combined_text) is None
    assert re.search(r"SG\.[0-9A-Za-z_-]{16,}", combined_text) is None
    assert re.search(r"AC[0-9a-fA-F]{32}", combined_text) is None


def test_documentation_covers_limits_failures_mocks_health_and_troubleshooting() -> None:
    guide_text = Path(INTEGRATION_DOC_FILE_PATH).read_text(encoding="utf-8")

    # Failure categories
    for category in ("TIMEOUT", "AUTH", "RATE_LIMIT", "VALIDATION", "PROVIDER", "NETWORK"):
        assert category in guide_text

    # Provider limits & reliability mechanisms
    for marker in (
        "MAX_ALLOWED_INTEGRATION_ATTEMPTS",
        "MIN_PROVIDER_TIMEOUT_SECONDS",
        "MAX_PROVIDER_TIMEOUT_SECONDS",
        "ensure_no_open_db_transaction",
        "CB_FAILURE_THRESHOLD",
        "160",
        "78",
    ):
        assert marker in guide_text

    # Local/mock testing guidance
    for mock_marker in (
        "FIELDOPS_USE_MOCK_PROVIDERS",
        "MOCK_SCENARIOS",
        "MockProviderProductionError",
        "pytest",
    ):
        assert mock_marker in guide_text

    # Health states and operational troubleshooting playbooks
    for ops_marker in ("READY", "DEGRADED", "UNAVAILABLE"):
        assert ops_marker in guide_text

    lowered = guide_text.lower()
    assert "notification" in lowered and "delivery" in lowered
    assert "google maps" in lowered or "geocod" in lowered
    assert "alert" in lowered and "timeout" in lowered


def test_validation_context_propagation_and_status_helpers() -> None:
    assert validate_doc_section("configuration") == "configuration"
    assert validate_doc_section("  operations ") == "operations"

    with pytest.raises(ValueError):
        validate_doc_section("")
    with pytest.raises(ValueError):
        validate_doc_section("invalid")

    status = get_integration_documentation_status()
    assert status["status"] == "DOCUMENTED"
    assert status["sections"] == list(INTEGRATION_DOC_SECTIONS)

    full_config = get_integration_documentation_config(
        tenant_id="tenant-123",
        entity_id="job-456",
        correlation_id="corr-789",
    )
    assert full_config["status"] == "DOCUMENTED"
    assert full_config["sections"] == list(INTEGRATION_DOC_SECTIONS)
    assert full_config["secrets_committed"] is False
    assert full_config["tenant_id"] == "tenant-123"
    assert full_config["entity_id"] == "job-456"
    assert full_config["correlation_id"] == "corr-789"

    filtered_config = get_integration_documentation_config(
        section="failure_handling",
        tenant_id="tenant-123",
        entity_id="job-456",
        correlation_id="corr-789",
    )
    assert filtered_config["status"] == "DOCUMENTED"
    assert filtered_config["sections"] == ["failure_handling"]

    default_result = add_integration_documentation()
    assert default_result == {
        "status": "DOCUMENTED",
        "sections": [
            "configuration",
            "contracts",
            "failure_handling",
            "testing",
            "operations",
        ],
    }

    result = add_integration_documentation(
        section="testing",
        tenant_id="tenant-abc",
        entity_id="tech-def",
        correlation_id="corr-ghi",
        run_checks=True,
    )
    assert result["status"] == "DOCUMENTED"
    assert result["sections"] == ["testing"]
    assert result["tenant_id"] == "tenant-abc"
    assert result["entity_id"] == "tech-def"
    assert result["correlation_id"] == "corr-ghi"
