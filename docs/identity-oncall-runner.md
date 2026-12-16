# Identity On-Call Runner

This is the deployment and acceptance guide for the Identity on-call agent.
No customer data, tokens, Slack user data, or local filesystem paths are stored
by this guide.

## What is deployed

The framework has two deterministic Slack routes:

1. A direct mention of the framework bot uses the Core planner.
2. A mention of `@oncall-identity-backend-engg` is handled by the oncall-slackbot.
   Its trusted hand-off tags the framework bot with the `identity` route marker.
   The framework strips the marker, uses the Identity lead, and retains that
   route for replies in the same thread.

The Identity lead plans among these dedicated service-group agents:

| Agent | Scope |
| --- | --- |
| UMS | profile, login, OTP, refresh, partner flows, and ownership boundaries |
| Communication | API, Kafka hand-off, consumer, and provider delivery |
| Location | `hs-user-service`, geo providers, and proxy-state |
| UM-DDS | GraphQL/domain-data composition and dependencies |
| Session | Session Tracking lifecycle and session deployment evidence |
| Operations | Harness, LaunchDarkly, Coralogix, and Atlassian evidence |

The source-derived Identity mapping covers UMS, Communication, Location, Session
Tracking, and UM-DDS. `um-token-service` is not assigned because it is
deprecated. Device Fingerprint is treated as Trust-owned and Passport/proto as
Core-owned.

## Deploy order

1. Deploy the framework revision with the Identity planner, agents, API tools,
   and Slack route handling.
2. Deploy the oncall-slackbot revision with the Identity custom message and
   deterministic team marker support.
3. Inject the variables listed at the end into the appropriate deployments.
4. Restart both deployments after configuration is present.
5. Confirm that the framework logs its Socket Mode connection and that the
   oncall-slackbot logs that `ONCALL_IDENTITY_BACKEND_ENGG` started.

The framework bot must be present in every channel where it should handle an
Identity hand-off and have Slack `app_mentions:read` and `chat:write` scopes.

## API wrapper policy

All tools are read-only. The UMS user and Session Tracking wrappers preserve
field names but mask PII and opaque identifiers before a result is returned,
audited, cached, or considered for learning. Communication, Location, and
UM-DDS wrappers are health-only.

| Tool | Contract |
| --- | --- |
| `identity_ums_get_user_operational_info` | hId lookup; direct identifiers masked |
| `identity_session_tracking_get_sessions_for_hid` | hId as service entity; returns active session details with identifiers and metadata masked |
| `identity_session_tracking_get_session_state` | exact session lookup; direct identifiers and metadata masked |
| `identity_communication_api_get_health` | status only |
| `identity_communication_consumer_get_health` | status only |
| `identity_user_service_get_health` | health status only |
| `identity_um_dds_get_health` | health text only |

Do not add UMS/profile/token/OTP APIs, Session mutation APIs, Communication
message APIs, Location lookup APIs, UM-DDS GraphQL queries, or direct database
tools without a separate reviewed PII and least-privilege design.

## Acceptance checks

Run these checks in a non-production channel first.

1. Mention the framework bot with a Core question. Confirm its thread response
   follows Core ownership and no Identity marker is visible to the model.
2. Mention `@oncall-identity-backend-engg` with an Identity incident. Confirm
   the oncall-slackbot tags the current PagerDuty on-call and the framework bot.
   Confirm the framework reply follows Identity service ownership.
3. Reply in that Identity thread by mentioning the framework bot again. Confirm
   it remains on the Identity route.
4. Send `[[oncall-team:identity]]` in a normal user mention. Confirm the
   framework does not start an Identity investigation; only the configured
   Identity on-call bot may emit that control marker.
5. Call each configured health wrapper in `pp`; it must return only its
   documented operational projection. Do not use customer identifiers for this
   smoke test.
6. For the UMS and Session wrappers, use an authorized test identity/session.
   Confirm field names are present and identifiers, email, phone, names, IP,
   device IDs, session IDs, keys, and metadata are masked.

## Local Playground test

Start the isolated local Playground with the framework's Compose override, then
open `http://localhost:8080/playground`:

```bash
podman compose -f compose.yaml -f compose.playground.yaml up -d
```

Choose **Identity** from the Playground's **Investigation team** selector before
submitting a question. This invokes the Identity lead and service-group agents
without Slack. It is suitable for planner, context, repository, and configured
read-only wrapper validation. Slack hand-off itself still requires the deployed
Slack apps and the dedicated acceptance checks above.

## Rollback

To stop Identity hand-offs without affecting direct framework mentions, remove
`ONCALL_IDENTITY_BACKEND_ENGG` from the oncall-slackbot `ONCALL_APPS` value and
restart that deployment. To disable only framework trust of the hand-off, remove
`slack.oncall_bot_user_id` from `configs/teams/identity.yaml` and restart the
framework. Do not rotate or print credentials as part of rollback.

## Environment variables

Add these to the relevant secret/config manager. Values are intentionally not
included here.

### Framework: existing shared connectors

```dotenv
POSTGRES_PASSWORD=
GITHUB_PAT=
BIFROST_LLM_API_KEY=
BIFROST_ROVO_MCP_JIRA_API_KEY=
BIFROST_ROVO_MCP_CONFLUENCE_API_KEY=
BIFROST_GITHUB_MCP_API_KEY=
BIFROST_SOURCEBOT_MCP_API_KEY=
BIFROST_HARNESS_MCP_API_KEY=
BIFROST_EKS_MCP_API_KEY=
CORALOGIX_NONPROD_MCP_API_KEY=
CORALOGIX_PROD_MCP_API_KEY=
LAUNCHDARKLY_SERVICE_TOKEN=
HARNESS_API_KEY=
SLACK_APP_TOKEN=
SLACK_BOT_TOKEN=
```

### Framework: Identity API wrapper secrets

```dotenv
IDENTITY_UMS_SECRET=
IDENTITY_SESSION_TRACKING_API_TOKEN=
```

All Identity non-secret configuration—including service/repository ownership,
Harness and LaunchDarkly mappings, endpoint roots, architecture context, and
the trusted Identity Slack app user ID—lives in `configs/teams/identity.yaml`.
Set `slack.oncall_bot_user_id` there from Slack app metadata; do not use the
public `@oncall-identity-backend-engg` handle as this value.

### Oncall-slackbot: Identity hand-off

```dotenv
ONCALL_APPS_ENABLED=true
ONCALL_APPS=...,ONCALL_IDENTITY_BACKEND_ENGG
PD_USER_ACCESS_TOKEN=
ONCALL_IDENTITY_BACKEND_ENGG_ONCALL_PD_SCHEDULE_ID=
ONCALL_IDENTITY_BACKEND_ENGG_ONCALL_SLACK_OAUTH_TOKEN=
ONCALL_IDENTITY_BACKEND_ENGG_ONCALL_SLACK_APP_TOKEN=
ONCALL_IDENTITY_BACKEND_ENGG_ONCALL_AGENT_TEAM=identity
# Optional only when the built-in framework-bot mention differs in this environment.
ONCALL_IDENTITY_BACKEND_ENGG_ONCALL_CUSTOM_MESSAGE=
# Required by the existing oncall-slackbot startup path; an empty value is valid
# when automatic ticketing is not used.
ONCALL_TICKETS_ENABLED_APPS=
GEMINI_API_KEY=
```
