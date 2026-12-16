# Replying as @hs-core-on-call

`hs-core-on-call` is the bot, not a user group. The app listens for `app_mention`,
then investigates and replies in the original message's thread. Existing direct
messages, clarification buttons, feedback, thread context and query audit remain
supported. Other users' mentions remain in the query; only the bot tag is removed.

## Slack app configuration

Configure the existing `hs-core-on-call` app in the Slack API dashboard; this
repository does not apply or synchronize Slack app settings. Enable Socket Mode
and subscribe to the `app_mention` bot event. The installed app needs
`app_mentions:read` and `chat:write`; channel history scopes are needed to read
thread context. Reinstall the app after changing scopes, then invite the bot into
the channels where it should respond.

Create an app-level token with `connections:write` for Socket Mode and obtain the
installed app's bot token. Enable the client in `configs/default.yaml`; inject
the tokens through the local/deployment secret environment:

```dotenv
SLACK_APP_TOKEN=<app-level token>
SLACK_BOT_TOKEN=<bot token>
```

`ENABLE_SLACK: true` and `SLACK_DENIED_CHANNEL_IDS` are non-secret settings in
`configs/default.yaml`. The denylist contains comma-separated Slack channel IDs
where the bot must ignore mentions. An empty list allows mentions in any channel
the bot has joined. The default configuration denies `#war-room` (`C04G3KFMVEJ`)
and allows other joined channels. Direct messages retain their existing behavior.

Rebuild/recreate the agent container after updating code/env. Check logs for
`Socket Mode connected`, then mention the bot with a question in a channel it has
joined. Mention it again for a follow-up. A tag-only reply inside an existing
thread asks it to investigate that thread; a tag without a question outside a
thread does not start an investigation. Mentions from other bots are processed;
CORE's own mentions and message edits are ignored. Redelivered mention/DM events
are deduplicated in-process for ten minutes.

`/healthz` reports API health, not proof of Slack connectivity. With missing Slack
credentials the app logs that Slack was not started while keeping the API running.
Local environments behind the corporate TLS proxy can reuse the trusted
`REQUESTS_CA_BUNDLE`; Slack HTTP/WebSocket clients share verified TLS context.

## Identity on-call hand-off

There are two deterministic flows. A direct mention of this framework bot uses
the Core planner. A mention of `@oncall-identity-backend-engg` is handled by the
oncall-slackbot, which tags this framework bot and emits `[[oncall-team:identity]]`.
The marker is accepted only when the sender's Slack user ID equals
`slack.oncall_bot_user_id` in `configs/teams/identity.yaml`; it is stripped
before model execution, and the selected Identity route is retained for later
replies in that thread. After a framework restart, it is recovered from Slack
thread history before any direct framework mention falls back to Core. Set this
non-secret value from the Identity on-call app's Slack metadata, never from its
public handle.

Configure the oncall-slackbot deployment with names only (values belong in its
secret manager):

```dotenv
ONCALL_APPS=...,ONCALL_UMS_ENGG
```

The `ONCALL_UMS_ENGG` custom message mentions the framework bot in the
whitelisted channel. A user cannot select the Identity planner merely by
writing the marker in a Slack message.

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
