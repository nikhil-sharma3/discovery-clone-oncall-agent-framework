# Replying as @hs-core-on-call

`hs-core-on-call` is the bot, not a user group. The app listens for `app_mention`,
then investigates and replies in the original message's thread. Existing direct
messages, clarification buttons, feedback, thread context and query audit remain
supported. Other users' mentions remain in the query; only the bot tag is removed.

## Slack app configuration

Use [the app manifest](../tools/config/slack_manifest.yaml) to create or update
the Slack app. It enables Socket Mode, bot mentions, direct messages and interactive
buttons. The bot token scopes are listed in that manifest. Reinstall the app after
scope changes, then invite the bot into the channels where it should respond.

Create an app-level token with `connections:write` for Socket Mode and obtain the
installed app's bot token. Put both in the local/deployment secret environment:

```dotenv
ENABLE_SLACK=true
SLACK_APP_TOKEN=<app-level token>
SLACK_BOT_TOKEN=<bot token>
SLACK_CHANNEL_IDS=
```

An empty `SLACK_CHANNEL_IDS` accepts bot mentions in joined channels when the
optional LaunchDarkly SDK channel switch is not configured. A comma-separated
list restricts channel mentions. If no explicit list is supplied and the SDK is
configured, the existing `SERVING_AGENT_CHANNEL_IDS` flag remains the channel
switch; an empty flag list disables channel mentions. The read-only LD REST
service token does not activate this SDK behavior. Direct messages retain their
existing behavior.

Rebuild/recreate the agent container after updating code/env. Check logs for
`Socket Mode connected`, then mention the bot with a question in a channel it has
joined. Mention it again for a follow-up. A tag-only reply inside an existing
thread asks it to investigate that thread; a tag without a question outside a
thread does not start an investigation. Bot messages and message edits are
ignored. Redelivered mention/DM events are deduplicated in-process for ten minutes.

`/healthz` reports API health, not proof of Slack connectivity. With missing Slack
credentials the app logs that Slack was not started while keeping the API running.
Local environments behind the corporate TLS proxy can reuse the trusted
`REQUESTS_CA_BUNDLE`; Slack HTTP/WebSocket clients share verified TLS context.

## Agent limits

`AGENT_MAX_TURNS=24` limits model/tool turns within each individual agent run,
including a teammate consulted through a tool. It prevents a runaway investigation
and is separate from `COLLABORATION_MAX_ROUNDS=3`, which limits shared assignments
and research follow-ups across the team. On turn exhaustion, the investigator
summarizes gathered evidence with tools disabled. The obsolete
`SERVICE_AGENT_MAX_TURNS` name is no longer used.

Reference: [Slack bot mention events](https://docs.slack.dev/reference/events/app_mention/),
[Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/),
[thread reads](https://docs.slack.dev/reference/methods/conversations.replies/).
