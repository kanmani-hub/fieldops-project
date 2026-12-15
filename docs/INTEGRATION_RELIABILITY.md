# Third-Party Integration Reliability & Operations Guide

## 1. Overview & Architecture Principles (`contracts`)

FieldOps integrates with four primary external provider ecosystems alongside internal runtime & communication services:
- **FCM / Expo Push (`fcm`)**: Technician mobile push notifications (`app/services/fcm.py`).
- **Twilio (`twilio`)**: Outbound SMS dispatch and delivery tracking (`app/services/sms/twilio_service.py`).
- **SendGrid / SMTP (`sendgrid`, `smtp`)**: Transactional customer & operational email (`app/services/notification_services.py`).
- **Google Maps (`google_maps`)**: Distance Matrix, travel time, traffic-aware ETA, route optimization, geocoding, and reverse geocoding (`app/services/google_maps_client.py`).

Core architectural guarantees:
1. **PostgreSQL Authoritative Source of Truth**: Domain entities (`jobs`, `technicians`, `notification_deliveries`, `notifications`, `audit_events`) remain authoritative in PostgreSQL. No database transaction or row lock may remain open while awaiting external provider I/O (`ensure_no_open_db_transaction` in `app/services/integration_timeouts.py`).
2. **Correlation & Tenant Propagation**: Every outbound provider call, retry, fallback, health check, log record, and failure alert carries `tenant_id`, entity identifiers (`entity_id`, `job_id`), and `correlation_id`.
3. **Secret & PII Hygiene**: Raw API keys, auth tokens, private keys, message bodies, phone numbers, email addresses, push tokens, and precise coordinates are scrubbed via `sanitize_integration_error` and `sanitize_log_text` (`app/services/integration_errors.py`, `app/services/integration_logs.py`).

---

## 2. Configuration & Environment Variables (`configuration`)

Never commit real secrets or production credentials to git or `.env` files. Supply all secrets from your deployment secret manager or runtime environment. Startup validation (`app/secret.py: validate_runtime_secrets`) rejects placeholder values and forbids test mocks in production/staging (`APP_ENV=production` or `staging`).

See [backend/.env.example](../backend/.env.example) for a non-secret configuration template.

### 2.1 Google Maps
| Variable | Required | Default / Limit | Notes |
| :--- | :--- | :--- | :--- |
| `GOOGLE_MAPS_API_KEY` | Live mode | No default | Must be injected via secret manager (`AIza...` format, non-placeholder). |
| `GOOGLE_MAPS_TIMEOUT_SECONDS` | No | `5.0` (`0.5`–`30.0`) | Upper timeout cap across Maps HTTP calls. |
| `GOOGLE_MAPS_MAX_RETRIES` | No | `3` (`1`–`5`) | Bounded transient retries for rate limits/network errors. |
| `GOOGLE_MAPS_RATE_LIMIT_PER_MINUTE` | No | `100` (`1`–`5000`) | Token bucket limit stored in Redis. |
| `GOOGLE_MAPS_QUOTA_ALERT_THRESHOLD` | No | `5` (`>= 2`) | Consecutive/total rate-limit failures before `quota_pressure` alert fires. |
| `GOOGLE_MAPS_BASE_URL` | No | Distance Matrix URL | Must use `https://` in production. |
| `GOOGLE_MAPS_GEOCODE_URL` | No | Geocode API URL | Must use `https://` in production. |

### 2.2 Twilio SMS
| Variable | Required | Default / Limit | Notes |
| :--- | :--- | :--- | :--- |
| `TWILIO_ACCOUNT_SID` | Live mode | None | Masked in verification/diagnostics (`AC...`); rejected if dummy/placeholder. |
| `TWILIO_AUTH_TOKEN` | Live mode | None | Never logged or returned in API responses. |
| `TWILIO_PHONE_NUMBER` | Live mode | None | Valid E.164 sender number. |
| `TWILIO_DRY_RUN` | No | `false` | `true` simulates sends locally without network calls. |
| `TWILIO_TEST_MODE` | No | `false` | `true` bypasses live Twilio SDK client creation. |
| `TWILIO_TIMEOUT_SECONDS` | No | `8.0` (`0.25`–`30.0`) | Applied to `TwilioHttpClient(timeout=...)`. |

### 2.3 SendGrid / SMTP Email
| Variable | Required | Default / Limit | Notes |
| :--- | :--- | :--- | :--- |
| `SENDGRID_API_KEY` | Live mode | None | Starts with `SG.`; validated without echoing key value. |
| `SENDGRID_FROM_EMAIL` | Live mode | `SMTP_FROM_EMAIL` | Validated email address; masked or omitted in logs. |
| `SENDGRID_TEST_MODE` | No | `false` | Simulates email acceptance (`status_code=202`, `simulated=True`). |

### 2.4 FCM / Expo Push
| Variable | Required | Default / Limit | Notes |
| :--- | :--- | :--- | :--- |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | Native FCM | None | JSON containing `project_id`, `client_email`, `private_key`. |
| `FIREBASE_CREDENTIALS_PATH` | Native FCM | `GOOGLE_APPLICATION_CREDENTIALS` | Path to service account JSON on disk. |
| `FIREBASE_PROJECT_ID` | Optional | Parsed from JSON | Explicit Firebase project ID override. |
| `EXPO_ACCESS_TOKEN` | Optional | None | Bearer token for Expo Push Service (`Bearer ***` redacted). |

### 2.5 Deployment & Mock Safety
| Variable | Required | Default | Notes |
| :--- | :--- | :--- | :--- |
| `APP_ENV` / `ENVIRONMENT` | Recommended | Development/test | `production` / `staging` enforces strict secret rules and blocks mocks. |
| `FIELDOPS_USE_MOCK_PROVIDERS` | Test only | `false` | **Strictly forbidden in `production` / `staging`** (`validate_runtime_secrets` fails startup). |

---

## 3. Contracts, Limits & Failure Handling (`contracts`, `failure_handling`)

### 3.1 Provider-Specific Operational Limits
- **Timeouts (`app/services/integration_timeouts.py`)**: Bounded globally to `[0.25s, 30.0s]` (`MIN_PROVIDER_TIMEOUT_SECONDS=0.25`, `MAX_PROVIDER_TIMEOUT_SECONDS=30.0`).
  - `google_maps`: `distance=2.0s`, `distance_matrix=4.0s`, `travel_time=4.0s`, `traffic_eta=4.0s`, `geocode=5.0s`, `reverse_geocode=5.0s`, `route_optimization=8.0s`
  - `twilio`: `send_sms=8.0s`, `lookup=5.0s`
  - `sendgrid` / `smtp`: `send_email=10.0s`
  - `fcm` / `expo`: `send_push=10.0s`
  - `ai_communication`: `generate_message=12.0s`
- **Retry Attempt Bounds (`app/services/integration_retry.py`)**: Hard cap `MAX_ALLOWED_INTEGRATION_ATTEMPTS = 5`. Per-class defaults (`DEFAULT_CLASS_MAX_ATTEMPTS`): `sms=3`, `twilio=3`, `email=3`, `sendgrid=3`, `push=3`, `fcm=3`, `expo=3`, `maps=3`, `google_maps=3`, `ai_communication=2`.
- **Exponential Backoff & Jitter**: `IntegrationRetryPolicy` / `ExponentialBackoffPolicy` (`strategy="exponential_with_jitter"`) scales exponentially (`base_delay_seconds * 2^(attempt - 1)`), caps delay strictly `<= max_delay_seconds` (default `16.0s`, hard cap `60.0s`), and applies `"equal"`, `"full"`, or `"bounded"` jitter to prevent concurrent retry storms.
- **Channel Limits**:
  - Twilio SMS: `SMS_MAX_LENGTH = 160`, `MAX_BULK_RECIPIENTS = 50`, `SMS_RATE_LIMIT_MAX = 5/min`, `SMS_DELIVERY_TTL_SECONDS = 86400`.
  - SendGrid Email: `EMAIL_SUBJECT_MAX_LENGTH = 78`, accepted codes `{200, 201, 202}`, transient codes `{408, 429, 500, 502, 503, 504}`.
  - Expo/FCM Push: `PUSH_TITLE_MAX_LENGTH = 50`, `PUSH_BODY_MAX_LENGTH = 160`, `MAX_PUSH_RETRIES = 5`.

### 3.2 Normalized Error Categories (`app/services/integration_errors.py`)
| Category | HTTP Status | Retryable | Trigger Examples & Expected Handling |
| :--- | :--- | :--- | :--- |
| `TIMEOUT` | `504` | Yes | `asyncio.TimeoutError`, `TimeoutError`, `requests.ReadTimeout` -> Bounded retry/backoff -> fallback (`haversine` / `FallbackETAService`) or terminal delivery failure. |
| `RATE_LIMIT` | `429` | Yes | HTTP `429`, `OVER_QUERY_LIMIT` -> Exponential backoff + quota pressure counter; opens circuit breaker if sustained. |
| `NETWORK` | `503` | Yes | `ConnectionError`, DNS/socket failure -> Bounded retry + safe fallback. |
| `PROVIDER` | `502` | Yes (5xx) | Upstream 5xx / `UnavailableError` -> Bounded retry up to `max_attempts`; 4xx permanent codes fail immediately. |
| `AUTH` | `502` | **No** | Invalid API key/token (`401`/`403`/`REQUEST_DENIED`) -> Immediate terminal failure; zero wasted retries; operator alert eligible. |
| `VALIDATION` | `422` | **No** | Invalid phone/email/coordinates/payload (`400`/`ValueError`) -> Immediate terminal rejection. |

### 3.3 Retry Idempotency & Terminal Failure Persistence
- **Idempotency**: `IntegrationRetryExecutor` checks Redis key `integration_retry:idem:{tenant_id}:{integration_class}:{idempotency_key}` before repeating side effects.
- **Terminal Failure Durability**: Exhausted or permanent failures update `NotificationDelivery` / `NotificationChannelDelivery` (`status="failed"`, sanitized reason) and record an `AuditEvent` (`event_type="INTEGRATION_TERMINAL_FAILURE"`) without rolling back unrelated `Job` state.
- **Fallbacks**: Google Maps distance failures fall back to `haversine` (`confidence="LOW"`, `provider_verified=False`); ETA falls back to `FallbackETAService`; circuit breaker opens at `CB_FAILURE_THRESHOLD = 5` failures for `CB_RECOVERY_TIMEOUT = 60s` (`cb:state:gmaps`).

### 3.4 HTTP Contracts & Endpoints
- Health & Readiness (`app/routes/health.py`, gated by `Permission.PLATFORM_HEALTH` except liveness):
  - `GET /health`
  - `GET /health/providers/status` -> `{"status": "ENABLED", "health_states": ["READY", "DEGRADED", "UNAVAILABLE"]}`
  - `GET /health/providers/config`
  - `GET /health/providers` (optional `?provider=fcm|twilio|sendgrid|google_maps`)
- Monitoring, Metrics & Alerts (`app/routes/admin_metrics.py`, `app/routes/alerts.py`):
  - `GET /admin/metrics/integrations/status` -> `{"status": "ENABLED", "metrics": ["calls", "success", "failure", "latency", "retry", "timeout", "fallback"]}`
  - `GET /admin/metrics/integrations` and `GET /admin/metrics/integrations/prometheus`
  - `GET /admin/metrics/providers/health` and `GET /admin/metrics/providers/prometheus`
  - `GET /admin/metrics/integrations/alerts/status`, `GET /admin/metrics/integrations/alerts/config`, `POST /admin/metrics/integrations/alerts/evaluate`
  - `GET /alerts/integrations/status`, `GET /alerts/integrations/config`, `POST /alerts/integrations/evaluate`
  - `GET /admin/metrics/maps/quota`

---

## 4. Local & Mock Provider Testing (`testing`)

Tests run deterministically without live API keys, SMS/email charges, or external network calls via `app/services/mock_providers.py` and `backend/tests/conftest.py`.

1. **Test-Only Activation**:
   - Explicitly enable via `FIELDOPS_USE_MOCK_PROVIDERS=true` in a non-production environment or pass `explicit_test_config=True`.
   - Use built-in pytest fixtures: `mock_providers`, `mock_fcm_provider`, `mock_twilio_provider`, `mock_sendgrid_provider`, `mock_google_maps_provider`.
   - Production/staging safety: calling `create_mock_providers(...)` or setting `FIELDOPS_USE_MOCK_PROVIDERS=true` under `APP_ENV=production` or `staging` raises `MockProviderProductionError` / startup `RuntimeError`.
2. **Supported Deterministic Scenarios (`MOCK_SCENARIOS`)**:
   - `success`: Deterministic ticket IDs, SIDs (`SM000...1`), HTTP `202` message IDs, and route distance/duration payloads.
   - `timeout`: Raises `TimeoutError` / `asyncio.TimeoutError` / `requests.ReadTimeout` cleanly.
   - `rate_limit`: Simulates HTTP `429` / `OVER_QUERY_LIMIT` / Twilio `429`.
   - `malformed_response`: Returns unexpected/corrupt response shapes to test defensive parsing.
   - `permanent_failure`: Simulates HTTP `400` / `403` `REQUEST_DENIED` to verify zero-retry termination.
   - Use `scenario_sequence=["timeout", "success"]` on any double to deterministically test retry recovery.
3. **Running Tests Locally** (from `backend/`):
   ```powershell
   ..\.venv\Scripts\python.exe -m pytest tests/test_add_mock_providers_for_testing.py -q
   ..\.venv\Scripts\python.exe -m pytest tests/test_add_provider_health_checks.py tests/test_add_integration_logs.py tests/test_add_integration_metrics.py tests/test_add_integration_failure_alerts.py -q
   ```

---

## 5. Operations, Observability & Troubleshooting (`operations`)

### 5.1 Health States, Logs, Metrics & Alerts
- **Health States**:
  - `READY`: Configuration valid AND live availability healthy (`circuit_state="CLOSED"`).
  - `DEGRADED`: Configured in `TEST_MODE`/`dry_run`, or circuit `OPEN`/`HALF_OPEN`, quota pressure active, or elevated timeouts/terminal failures.
  - `UNAVAILABLE`: Missing/invalid credentials (`config_ready=False`) or live probe unavailable.
- **Structured Integration Logs**: Consistent event names (`integration.call.started`, `integration.call.succeeded`, `integration.call.retried`, `integration.call.fallback`, `integration.call.failed`) containing `provider`, `operation`, `status`, `latency_ms`, and `correlation_id`.
- **Alert Types & Thresholds**: `provider_failure` (default count `3`, or timeout rate `>= 0.5` over `>= 4` calls), `quota_pressure` (`>= 3` rate-limit failures or `metrics:maps_quota_pressure_active=1`), `retry_exhaustion` (`>= 1` terminal exhaustion). Repeated alerts within `cooldown_seconds=300` are grouped via `group_key` and routed to `InAppNotification` (`notifications`), `AuditEvent` (`INTEGRATION_FAILURE_ALERT`), Redis Pub/Sub `dispatch_events`, and `MetricsCollector`.

### 5.2 Troubleshooting Playbooks
1. **Notification Delivery Failure (Twilio / SendGrid / FCM)**:
   - Call `GET /health/providers` to separate `config_readiness` (`UNCONFIGURED`/`TEST_MODE`) from `live_availability`.
   - Filter logs by `correlation_id` to inspect the full `integration.call.retried` -> `integration.call.failed` sequence and `error_category`.
   - Query PostgreSQL `notification_deliveries`, `notification_channel_deliveries`, and `audit_events` (`INTEGRATION_TERMINAL_FAILURE`) by `tenant_id` and `job_id`.
   - For `AUTH` failures (`401`/`403`): rotate the secret in the secret manager without logging keys. For permanent `DeviceNotRegistered`: technician token is cleared automatically until re-registered.
2. **Google Maps / Routing / Geocoding Degradation**:
   - Inspect `GET /admin/metrics/maps/quota` and `GET /health/providers?provider=google_maps`.
   - If `circuit_state="OPEN"`, verify upstream Google Cloud billing/quota limits; distance & ETA automatically fall back to Haversine / `FallbackETAService` (`confidence="LOW"`).
   - Inspect `metrics:provider_timeouts_by_op:google_maps:*` or `GET /admin/metrics/integrations?provider=google_maps` to isolate slow operations (`distance`, `geocode`, `route_optimization`).
3. **Alert Storms or High Timeout Rates**:
   - Inspect `GET /admin/metrics/integrations/prometheus` (`fieldops_integration_timeout_total`, `fieldops_integration_retry_total`) to confirm whether Redis is degraded (in-memory collector continues tracking).
   - Check `InAppNotification` (`type="integration_alert"`) `notification_metadata["grouped_count"]` for occurrence counts rather than creating duplicate tickets.
