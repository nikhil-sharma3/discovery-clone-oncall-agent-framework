# Identity user and session lookup tools

The on-call framework exposes eight Identity read wrappers. They are for
on-call diagnostics only, never customer support or bulk lookup. The UMS tools
ask only for missing required parameters; they do not ask users to reconfirm
authorization.

| Tool | Upstream route | Inputs | Returned fields |
| --- | --- | --- | --- |
| `identity_ums_get_user_operational_info` | `GET /v3/users/internal/woup/user-info` | `hId`; defaults to prod / `in` | complete user field names; PII values masked |
| `identity_ums_get_user_info` | `GET /v1/web/{countryCode}/user/{hId}/info` | `hId`; defaults to prod / `in` | `description.user` source DTO field names; PII values masked |
| `identity_session_tracking_get_sessions_for_hid` | `POST /sts/v1/sessions/get-session` | `hId`; defaults to prod / `in` | active sessions for the hId as service entity; PII and opaque values masked |
| `identity_session_tracking_get_session_state` | `POST /sts/v1/sessions/get-session` | service entity, session ID; defaults to prod / `in` | one exact session; PII and opaque values masked |
| `identity_communication_api_get_health` | `GET /actuator/health` | environment | top-level status only |
| `identity_communication_consumer_get_health` | `GET /actuator/health` | environment | top-level status only |
| `identity_user_service_get_health` | `GET /healthy` | environment | health message, status, timestamp |
| `identity_um_dds_get_health` | `GET /health` | environment | health text only |

The UMS route supports phone and hId selectors upstream, but the wrapper fixes
the selector to `hId`. It retains the upstream fields while masking hId, names,
email, phone, and external-auth ID. Session Tracking supports a bounded read of
all active sessions for one hId/service entity, or an exact session-id filter.
Both retain operational field names while masking session ID, service entity,
IP address, device ID, partition keys, and metadata.

When an environment or country is not supplied, a UMS lookup first uses `prod`
and `in`. If that returns not found, the agent asks for the actual country and
environment before it retries.

The user-information wrapper follows the UMS controller and response DTO: it invokes
the hId-only legacy route and allowlists `description.user` fields (`hId`,
`pId`, `email`, `phone`, `extAuthId`, `fname`, `lname`, `joinedOn`, `userType`,
and `subscriptions`) plus `message` and `appCode`. Identifiers, contacts,
external-auth IDs, and names are redacted; arbitrary response fields and cookies
are never returned.

The endpoint roots are non-secret, reviewable team configuration in
`configs/teams/identity.yaml` under `api_base_urls`. Do not duplicate them in
deployment environment variables.

Inject the service-scoped credentials from the deployment secret manager; do
not put their values in a context, repository, learning record, or config file.

```text
IDENTITY_UMS_SECRET
IDENTITY_SESSION_TRACKING_API_TOKEN
```

UMS expects its service-to-service credential in `secret`; set
`IDENTITY_UMS_SECRET` to the complete secret value. The wrapper sends the
required country code in `X-Country-Code`. Session Tracking
validates its `Authorization` header directly. Set
`IDENTITY_SESSION_TRACKING_API_TOKEN` to the complete credential format expected
by that service (for example, including any scheme or `KEY` prefix), not an
assumed Bearer token. Both wrappers redact their sensitive inputs before audit,
tool-cache, and learning boundaries; output is also field-allowlisted.
