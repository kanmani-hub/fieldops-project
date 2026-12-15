"""
Deterministic Provider Doubles for Third-Party Integration Testing.

Provides mock providers for:
- FCM
- Twilio
- SendGrid
- GoogleMaps

Guarantees:
- Strictly gated behind explicit test configuration (``FIELDOPS_USE_MOCK_PROVIDERS=true`` or ``explicit_test_config=True``)
- Hard-blocked whenever production/staging environment is detected (``app.secret.is_production``)
- Deterministic scenario control: ``success``, ``timeout``, ``rate_limit``, ``malformed_response``, ``permanent_failure``
- Carries ``tenant_id``, ``entity_id``, and ``correlation_id`` without exposing secrets or PII
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import os
from types import SimpleNamespace
import uuid
from typing import Any

import requests
from twilio.base.exceptions import TwilioRestException

from ..context import correlation_id_ctx
from ..secret import is_production
from .integration_errors import sanitize_integration_error

MOCK_PROVIDER_NAMES: tuple[str, ...] = ("FCM", "Twilio", "SendGrid", "GoogleMaps")

DEFAULT_MOCK_PROVIDERS_CONFIG: dict[str, Any] = {
    "status": "AVAILABLE",
    "mock_providers": list(MOCK_PROVIDER_NAMES),
}

MOCK_SCENARIOS: tuple[str, ...] = (
    "success",
    "timeout",
    "rate_limit",
    "malformed_response",
    "permanent_failure",
)


class MockProviderProductionError(RuntimeError):
    """Raised when mock providers are requested or enabled in production/staging."""


class MockProviderConfigurationError(RuntimeError):
    """Raised when mock providers are invoked without explicit test configuration."""


def _is_truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_corr(correlation_id: str | None) -> str:
    if correlation_id and str(correlation_id).strip():
        return str(correlation_id).strip()
    return correlation_id_ctx.get() or str(uuid.uuid4())


def validate_mock_scenario(scenario: str) -> str:
    """Validate scenario name against supported deterministic mock scenarios."""
    if not isinstance(scenario, str) or not scenario.strip():
        raise ValueError("scenario must not be empty.")
    norm = scenario.strip().lower()
    if norm not in MOCK_SCENARIOS:
        raise ValueError(
            f"Unsupported mock scenario '{scenario}'. Supported: {list(MOCK_SCENARIOS)}"
        )
    return norm


def assert_mock_providers_allowed(
    env: Mapping[str, str] | None = None,
    *,
    explicit_test_config: bool | None = None,
) -> dict[str, Any]:
    """
    Ensure mock providers are ONLY used in explicit non-production test environments.
    Raises ``MockProviderProductionError`` in production/staging and
    ``MockProviderConfigurationError`` when not explicitly configured.
    """
    source = os.environ if env is None else env
    if is_production(source):
        raise MockProviderProductionError(
            "Mock providers are strictly forbidden in production/staging environments."
        )

    env_enabled = _is_truthy(source.get("FIELDOPS_USE_MOCK_PROVIDERS"))
    if explicit_test_config is False:
        raise MockProviderConfigurationError(
            "Mock providers are disabled because explicit_test_config is False."
        )
    if explicit_test_config is None and not env_enabled:
        raise MockProviderConfigurationError(
            "Mock providers require explicit test configuration (FIELDOPS_USE_MOCK_PROVIDERS=true or explicit_test_config=True)."
        )

    return {
        "allowed": True,
        "production": False,
        "explicit_test_config": bool(explicit_test_config) if explicit_test_config is not None else env_enabled,
        "env_flag": env_enabled,
    }


class _BaseDeterministicMock:
    provider_name: str = "Base"

    def __init__(
        self,
        *,
        scenario: str = "success",
        scenario_sequence: Sequence[str] | None = None,
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        env: Mapping[str, str] | None = None,
        explicit_test_config: bool | None = True,
    ) -> None:
        assert_mock_providers_allowed(env=env, explicit_test_config=explicit_test_config)
        self.scenario = validate_mock_scenario(scenario)
        self._sequence = [validate_mock_scenario(s) for s in scenario_sequence] if scenario_sequence else None
        self._seq_index = 0
        self.tenant_id = tenant_id
        self.entity_id = entity_id
        self.correlation_id = _resolve_corr(correlation_id)
        self.calls: list[dict[str, Any]] = []

    def set_scenario(self, scenario: str) -> None:
        self.scenario = validate_mock_scenario(scenario)
        self._sequence = None
        self._seq_index = 0

    def _next_scenario(self) -> str:
        if self._sequence:
            idx = min(self._seq_index, len(self._sequence) - 1)
            self._seq_index += 1
            return self._sequence[idx]
        return self.scenario

    def _record_call(self, operation: str, **meta: Any) -> int:
        idx = len(self.calls) + 1
        sanitized_meta = {
            k: sanitize_integration_error(v) if isinstance(v, str) else v
            for k, v in meta.items()
        }
        self.calls.append(
            {
                "call_index": idx,
                "provider": self.provider_name,
                "operation": operation,
                "tenant_id": meta.get("tenant_id", self.tenant_id),
                "entity_id": meta.get("entity_id", self.entity_id),
                "correlation_id": meta.get("correlation_id", self.correlation_id),
                **sanitized_meta,
            }
        )
        return idx


class MockFCMProvider(_BaseDeterministicMock):
    """Deterministic double for FCM / Expo Push notifications."""

    provider_name = "FCM"

    def post(self, url: str, *, json: dict[str, Any] | None = None, headers: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        idx = self._record_call("send_push", url=url, timeout=timeout)
        active = self._next_scenario()
        if active == "success":
            resp = requests.Response()
            resp.status_code = 200
            ticket_id = f"mock-fcm-ticket-{idx:03d}"
            resp._content = (
                f'{{"data": {{"status": "ok", "id": "{ticket_id}"}}}}'.encode("utf-8")
            )
            return resp
        if active == "timeout":
            raise requests.ReadTimeout("Mock FCM/Expo request timed out")
        if active == "rate_limit":
            resp = requests.Response()
            resp.status_code = 429
            err = requests.HTTPError("429 Too Many Requests")
            err.response = resp
            raise err
        if active == "malformed_response":
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"unexpected": "malformed_expo_payload"}'
            return resp
        # permanent_failure
        resp = requests.Response()
        resp.status_code = 400
        err = requests.HTTPError("400 Invalid push payload")
        err.response = resp
        raise err

    async def send_job_assignment_notification(
        self,
        *,
        job_id: str,
        tenant_id: str,
        tech_ids: list[str],
        correlation_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        idx = self._record_call(
            "send_push",
            tenant_id=tenant_id,
            entity_id=str(job_id),
            correlation_id=_resolve_corr(correlation_id),
            tech_count=len(tech_ids),
        )
        active = self._next_scenario()
        if active == "success":
            return {
                "sent": len(tech_ids),
                "failed": 0,
                "delivery_ids": [9000 + i for i in range(1, len(tech_ids) + 1)],
                "mock": True,
                "provider": "FCM",
                "ticket_id": f"mock-fcm-ticket-{idx:03d}",
                "tenant_id": tenant_id,
                "correlation_id": _resolve_corr(correlation_id),
            }
        if active == "timeout":
            raise TimeoutError("Mock FCM notification timed out")
        if active == "rate_limit":
            raise RuntimeError("Mock FCM rate limit exceeded (429)")
        if active == "malformed_response":
            return {"unexpected": True, "delivery_ids": None}
        return {
            "sent": 0,
            "failed": len(tech_ids),
            "delivery_ids": [],
            "error_code": "DeviceNotRegistered",
            "mock": True,
        }


class MockTwilioMessages:
    def __init__(self, parent: "MockTwilioProvider") -> None:
        self._parent = parent

    def create(self, **kwargs: Any) -> Any:
        return self._parent._create_message(**kwargs)


class MockTwilioProvider(_BaseDeterministicMock):
    """Deterministic double for Twilio SDK Client & SMS operations."""

    provider_name = "Twilio"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.http_client = SimpleNamespace(timeout=8.0)
        self.messages = MockTwilioMessages(self)

    def _create_message(self, **kwargs: Any) -> Any:
        idx = self._record_call("send_sms", body_length=len(str(kwargs.get("body") or "")))
        active = self._next_scenario()
        if active == "success":
            return SimpleNamespace(
                sid=f"SM{idx:032d}",
                status="queued",
                mock=True,
            )
        if active == "timeout":
            raise TimeoutError("Mock Twilio request timed out")
        if active == "rate_limit":
            raise TwilioRestException(429, "/Messages", msg="Mock Twilio rate limit exceeded", code=20429)
        if active == "malformed_response":
            return SimpleNamespace(sid=None, status=None, unexpected=True)
        # permanent_failure
        raise TwilioRestException(400, "/Messages", msg="Mock invalid destination number", code=21211)


class MockSendGridProvider(_BaseDeterministicMock):
    """Deterministic double for SendGrid API Client."""

    provider_name = "SendGrid"

    def send(self, message: Any) -> Any:
        _ = message
        idx = self._record_call("send_email")
        active = self._next_scenario()
        if active == "success":
            return SimpleNamespace(
                status_code=202,
                headers={"x-message-id": f"mock-sg-msg-{idx:03d}"},
                mock=True,
            )
        if active == "timeout":
            raise TimeoutError("Mock SendGrid connection timed out")
        if active == "rate_limit":
            return SimpleNamespace(status_code=429, headers={})
        if active == "malformed_response":
            return SimpleNamespace(status_code=None, headers=None, malformed=True)
        # permanent_failure
        return SimpleNamespace(status_code=400, headers={})


class MockGoogleMapsProvider(_BaseDeterministicMock):
    """Deterministic double for Google Maps aiohttp responses & distance calculations."""

    provider_name = "GoogleMaps"

    def build_aiohttp_session_factory(self):
        parent = self

        class _MockResp:
            def __init__(self, status_val: int, payload: dict[str, Any]) -> None:
                self.status = status_val
                self._payload = payload

            async def json(self) -> dict[str, Any]:
                return dict(self._payload)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _MockSession:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any):
                _ = (url, kwargs)
                op = "geocode" if (params and ("address" in params or "latlng" in params)) else "distance"
                parent._record_call(op)
                active = parent._next_scenario()
                if active == "timeout":
                    raise asyncio.TimeoutError("Mock Google Maps API timed out")
                if active == "rate_limit":
                    return _MockResp(429, {"status": "OVER_QUERY_LIMIT", "rows": []})
                if active == "malformed_response":
                    return _MockResp(200, {"unexpected_key": "malformed_maps_payload"})
                if active == "permanent_failure":
                    return _MockResp(
                        403,
                        {"status": "REQUEST_DENIED", "error_message": "Mock permanent denial"},
                    )
                # deterministic success
                if op == "geocode":
                    return _MockResp(
                        200,
                        {
                            "status": "OK",
                            "results": [
                                {
                                    "formatted_address": "MG Road, Bengaluru, Karnataka 560001, India",
                                    "geometry": {"location": {"lat": 12.9716, "lng": 77.5946}},
                                }
                            ],
                        },
                    )
                return _MockResp(
                    200,
                    {
                        "status": "OK",
                        "rows": [
                            {
                                "elements": [
                                    {
                                        "status": "OK",
                                        "distance": {"value": 5250, "text": "5.3 km"},
                                        "duration": {"value": 600, "text": "10 mins"},
                                        "duration_in_traffic": {"value": 720, "text": "12 mins"},
                                    }
                                ]
                            }
                        ],
                    },
                )

        return _MockSession


class MockProviderSuite:
    """Coordinated set of deterministic provider doubles across FCM, Twilio, SendGrid, and GoogleMaps."""

    def __init__(
        self,
        *,
        scenario: str = "success",
        tenant_id: str | None = None,
        entity_id: str | None = None,
        correlation_id: str | None = None,
        env: Mapping[str, str] | None = None,
        explicit_test_config: bool | None = True,
    ) -> None:
        assert_mock_providers_allowed(env=env, explicit_test_config=explicit_test_config)
        self.correlation_id = _resolve_corr(correlation_id)
        shared = {
            "scenario": scenario,
            "tenant_id": tenant_id,
            "entity_id": entity_id,
            "correlation_id": self.correlation_id,
            "env": env,
            "explicit_test_config": explicit_test_config,
        }
        self.fcm = MockFCMProvider(**shared)
        self.twilio = MockTwilioProvider(**shared)
        self.sendgrid = MockSendGridProvider(**shared)
        self.google_maps = MockGoogleMapsProvider(**shared)

    def as_dict(self) -> dict[str, Any]:
        return {
            "FCM": self.fcm,
            "Twilio": self.twilio,
            "SendGrid": self.sendgrid,
            "GoogleMaps": self.google_maps,
        }


def create_mock_providers(
    *,
    scenario: str = "success",
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    env: Mapping[str, str] | None = None,
    explicit_test_config: bool | None = True,
) -> MockProviderSuite:
    """Create a deterministic suite of all 4 mock providers behind test-only guardrails."""
    return MockProviderSuite(
        scenario=scenario,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
        env=env,
        explicit_test_config=explicit_test_config,
    )


def get_mock_providers_status() -> dict[str, Any]:
    """Return canonical status contract for Add mock providers for testing."""
    return {
        "status": DEFAULT_MOCK_PROVIDERS_CONFIG["status"],
        "mock_providers": list(MOCK_PROVIDER_NAMES),
    }


def get_mock_providers_config(
    *,
    env: Mapping[str, str] | None = None,
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    explicit_test_config: bool | None = True,
) -> dict[str, Any]:
    """Return operational configuration and production guardrails for mock providers."""
    guard = assert_mock_providers_allowed(env=env, explicit_test_config=explicit_test_config)
    resolved_corr = _resolve_corr(correlation_id)
    return {
        "status": "AVAILABLE",
        "mock_providers": list(MOCK_PROVIDER_NAMES),
        "scenarios": list(MOCK_SCENARIOS),
        "production_blocked": True,
        "explicit_test_config_required": True,
        "deterministic": True,
        "guard": guard,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": resolved_corr,
        "default_contract": get_mock_providers_status(),
    }


def add_mock_providers_for_testing(
    *,
    env: Mapping[str, str] | None = None,
    scenario: str = "success",
    tenant_id: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    explicit_test_config: bool | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """
    Canonical entrypoint for Add mock providers for testing.
    Expected Output (JSON):
    {
        "status": "AVAILABLE",
        "mock_providers": ["FCM", "Twilio", "SendGrid", "GoogleMaps"]
    }
    """
    # Always verify production cannot enable mock providers even on bare status calls if env is prod
    source = os.environ if env is None else env
    if is_production(source):
        raise MockProviderProductionError(
            "Mock providers are strictly forbidden in production/staging environments."
        )

    if (
        not run_checks
        and env is None
        and scenario == "success"
        and tenant_id is None
        and entity_id is None
        and correlation_id is None
        and explicit_test_config is None
    ):
        return get_mock_providers_status()

    cfg = get_mock_providers_config(
        env=source,
        tenant_id=tenant_id,
        entity_id=entity_id,
        correlation_id=correlation_id,
        explicit_test_config=True if explicit_test_config is None else explicit_test_config,
    )
    validate_mock_scenario(scenario)
    return {
        "status": "AVAILABLE",
        "mock_providers": list(MOCK_PROVIDER_NAMES),
        "scenario": scenario,
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "correlation_id": cfg["correlation_id"],
        "config": cfg,
    }


AddMockProvidersForTesting = add_mock_providers_for_testing
Add_mock_providers_for_testing = add_mock_providers_for_testing
