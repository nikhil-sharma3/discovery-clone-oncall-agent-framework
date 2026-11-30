# Gamepad read APIs

The Gamepad API tools are available to all agents. They read Kubernetes
application settings for the `hs-core` and `auth` Gamepad teams, application
scaling ladders, and configured scaling metrics. The tools make GET requests
only.

`GAMEPAD_NONPROD_BASE_URL` and `GAMEPAD_PROD_BASE_URL` in
`configs/default.yaml` select the non-production and production hosts. The
non-production default is `https://gamepad-dev.pp.hotstar-labs.com`; production
uses `https://gamepad.hotstar-labs.com`.

Gamepad requires a personal API token in the `TOKEN` request header. Generate
one in each Gamepad environment's profile menu and store them in the deployment
secret manager as `GAMEPAD_NONPROD_API_TOKEN` and `GAMEPAD_PROD_API_TOKEN`; do
not commit either token. For local Compose, export both variables before
starting the agent.

Application lookup follows
`GET /api/v1/applications/{datacenter}/{team}/{name}`. The `datacenter` is the
Gamepad environment: non-prod accepts `develop`, `qa`, `preprod`, or `load`; prod
accepts `sgp`, `eu`, or `mum`. The `team` is `hs-core` or `auth`. When the
application name is unknown, use the matching application-list tool and filter
its `team_name` field; list results are restricted to `id`, `datacenter_id`,
`team_name`, and `name` to keep discovery output small. Then call the
team-specific application tool with that exact name. It returns application
configuration, including baseline pod settings. Use the returned application ID with
`gamepad_prod_get_k8s_scaling_ladder` or
`gamepad_nonprod_get_k8s_scaling_ladder` to read concurrency thresholds and
target instance counts. Use the matching prod/non-prod list or get scaling
metric tool to inspect metric definitions. The metrics endpoint is global to
the Gamepad token's visibility, so only report metrics relevant to the
hs-core/auth application under review.

Source: [User Facing APIs in Gamepad](https://hotstar.atlassian.net/wiki/spaces/DEV/pages/4074537410/User+Facing+APIs+in+Gamepad)
