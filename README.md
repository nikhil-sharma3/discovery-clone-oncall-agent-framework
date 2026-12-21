# Core On-call Agent

An on-call assistant for Backend Foundations and related team queries. CORE coordinates agents, preserves shared findings, and brings their work into one response. Agents share a catalog of read tools. Each role guides the context an agent starts with, which tools it prefers, and how it approaches a task. The bot handles debugging, deployment/status checks, operations, architecture, capabilities, and other questions.

## Architecture

```mermaid
flowchart LR
    U[User / Slack thread] --> UI[Playground or API]
    UI --> C[CORE team lead and router]
    C <--> A[Service agents<br/>PComp · GQL · Layout · Auth]
    C <--> O[Operational agents<br/>Deployment · LaunchDarkly · Coralogix · Atlassian]
    A <--> O
    C --> K[Knowledge]
    A --> V[Verification]
    O --> V
    K --> DB[(PostgreSQL<br/>approved learnings)]
    A --> S[Shared read-only sources<br/>repository cache · GitHub · Sourcebot · MCPs]
    O --> S
    A --> R[Online next-tool ranker<br/>shared across teams]
    O --> R
    R <--> RW[(Shared sparse weights<br/>task and outcome features)]
    R --> M[LLM call<br/>tool schema + recommendation]
    M --> S
    S --> E[Tool results]
    E --> V
    E --> G
    V --> G[Online MCP/tool guidance<br/>useful finding links + failures]
    G <--> GW[(Shared guidance by<br/>MCP/source + tool)]
    GW --> M
    V --> F[Final response]
    F --> UI
```

**Agents:** PComp, GQL Router, Layout, Auth Services, Deployment, LaunchDarkly, Coralogix, Atlassian, Knowledge, and CORE. CORE owns the initial evidence pass and task plan, coordinates collaboration, and collates findings. Verification checks findings against evidence. The next-tool ranker and MCP/tool guidance store are shared across agent roles and teams; the ranker still uses task and recent-outcome context, while guidance is keyed by MCP/source and tool. Guidance evolves from calls linked to completed findings and from failures—not from success status alone. See the detailed [architecture and source context](docs/core-architecture-sources.md), and [agent diagram](docs/agent-architecture.svg).

## Run locally

Requirements: Podman Compose (or Docker Compose) and a Bifrost LLM virtual key.

```bash
cp .env.example .env
# Add BIFROST_LLM_API_KEY to .env. Add MCP keys for the sources you want to use.
```

`configs/default.yaml` is the non-secret configuration. It currently enables the PP Aurora database. For a database-free local run, change `DATABASE_ENABLED: false` before starting:

```bash
podman compose up --build
```

Open [http://localhost:8080/playground](http://localhost:8080/playground). Health is at [http://localhost:8080/healthz](http://localhost:8080/healthz); API and tool catalog are available at `/query` and `/tools`. Stop with `podman compose down`.

### Layout Service read tools

The agent exposes paired read tools for the direct Layout Service serving API
and its NGINX proxy/cache. Each tool accepts `dev`, `qa`, or `pp`; configured
roots are in `configs/default.yaml`
and can be overridden with the corresponding `LAYOUT_SERVICE_BASE_URL_*` and
`LAYOUT_SERVICE_NGINX_BASE_URL_*` environment variables. Direct tools are named
`layout_service_*`; matching proxy tools are named `layout_service_nginx_*`.
Call the pair with the same environment and request parameters to compare LS
origin output with the response from the proxy layer. Both return LS
layout/configuration responses before PComp fetches downstream data and builds
the client response, along with HTTP status and selected cache-related response
headers where present.

PComp's commons client can return its own in-process cached value without
contacting NGINX. A proxy read therefore does not prove the value currently held
by a particular PComp pod; use PComp runtime evidence when that distinction
matters.

### Pod replacement and async work

Playground investigations, learning discussions, and Slack event payloads are stored as jobs in the configured PostgreSQL database. Slack events are acknowledged after their payload is stored. Job inputs, uploaded files, progress events, and results are shared across replicas, so a replacement pod can process queued work and the browser can keep polling the same job ID. A worker lease is renewed during long runs; if a pod disappears, another worker can reclaim its request after the lease expires and rerun it from the stored input. Completed job records, including retained input attachments, are removed after `PLAYGROUND_JOB_TTL_SECONDS` (30 minutes by default). Cleanup runs periodically, every `PLAYGROUND_JOB_CLEANUP_INTERVAL_SECONDS` (5 minutes by default); queued work that has not started within the TTL is marked expired, while running jobs are kept until they finish or exhaust their recovery attempts.

Each Playground conversation has its own URL. The Share link button copies a URL that loads the saved transcript on another browser or pod. Conversation transcripts expire after `PLAYGROUND_CONVERSATION_TTL_SECONDS` (30 days by default); configure this separately from async job retention.

Database retention runs in bounded batches from the durable job worker, even when no new query is being recorded. Audit and feedback rows are retained for 14 days, expired share links and completed job payloads are removed after their TTLs, expired token-rate records are removed after one hour, and pending or rejected learning proposals expire after 30 days (`LEARNING_REVIEW_RETENTION_DAYS`). Successful tool examples expire after 180 days and are capped at 500 per database/tool pair. Approved learnings are retained because they are the reviewed knowledge base; deleting one requires an explicit review action.

This recovery requires `DATABASE_ENABLED: true` and a shared, persistent PostgreSQL database. With persistence disabled, async jobs remain process-local and cannot survive a pod restart. `/healthz` is a liveness endpoint; use `/readyz` as the Kubernetes readiness probe so a pod is removed from service when its shared database is unreachable. Deployments should allow a replacement pod to become ready before terminating the old pod.

The additive base schema is in `schema.sql`. Startup applies only numbered SQL
files under `migrations/versions/`, once and in order, while holding the
database advisory lock. Each DDL/data migration and its `schema_migrations`
ledger entry commit together, so concurrent pods cannot partially apply or
duplicate a migration. Other scripts under `migrations/` remain manual-only.
Treat applied version files as immutable and add a new version for later
changes.

### Local playground with persistent learning storage

Use the playground Compose override to run an isolated pgvector database in a named Podman volume. This keeps local learning and approval data off PP Aurora:

```bash
# Add POSTGRES_PASSWORD to .env
podman compose -f compose.yaml -f compose.playground.yaml up -d
```

Set `POSTGRES_PASSWORD` in `.env` before starting. If your network uses Netskope or Zscaler TLS inspection, create the local trusted CA bundle first with `.venv/bin/python scripts/setup-hive-local-ca.py`; Compose uses it for verified outbound requests. The override bind-mounts the current source tree, so code and UI edits are picked up by rebuilding/restarting the agent container without baking local config into the image. If the local agent image does not exist yet, build it once with `podman compose build agent`. Open [http://localhost:8080/playground](http://localhost:8080/playground), review proposals at `/learnings/review`, and explore either graph at `/learnings/graph`. The local database uses the persistent `playground-learning-data` volume. Use `podman compose -f compose.yaml -f compose.playground.yaml down -v` only when you want to delete that volume and its data.

Repository tools read team repositories from the shared Git cache first. An explicitly named Hotstar dependency accessible to the configured GitHub credential can also be fetched for an investigation without joining the trunk refresh list. With historical fetching enabled, missing tags, branches and commits are shallow-fetched into a bare repository for the current investigation. Reads, searches, listings and diffs reuse that snapshot until the investigation ends. The service removes the temporary directory on completion and checks for abandoned directories at startup and every five minutes. Active investigations hold filesystem locks across processes.

The refresh worker checks Git connectivity on initial load and daily. On a local integrity failure or a persistent Git lock, it builds and verifies a clean copy before publishing it. Active investigations retain a lease on their original copy. Later refresh cycles reclaim retired copies after their readers finish. Monitor `oncall_agent_repository_cache_last_success_timestamp_seconds` by repository and the `stale` state of `oncall_agent_repository_cache_repositories` for snapshots whose refresh failed. Authentication and network failures retain the cached data and are retried on the normal schedule.



## Environment values

Put credentials only in `.env` locally or inject them from Vault in deployment. Keep URLs, feature switches, model settings, environments, and database host/port in `configs/default.yaml`. `.env.example` lists supported secret names; only configure integrations the service should use.

The investigation research-call budget uses `INVESTIGATION_MAX_INPUT_TOKENS`, which defaults to 1,200,000 cumulative input tokens shared across the whole investigation and all agents. CORE's final synthesis has no separate token budget, so it can finish reconciling gathered evidence after research stops. Collation remains bounded by the agent turn limit. The framework reports collation token usage for visibility; those tokens do not count against the shared research budget.

Read-only tool responses are capped at 500,000 characters. Responses over 100,000 characters are cached. Structured records are ranked against the investigation, delegated task, and tool filters, then sent in batches of about 20,000 characters without splitting records where possible. Oversized records or unstructured text are split into smaller pieces. Agents can retrieve more by evidence ID and batch index; each batch reports its position and whether more results remain.

| Secret | Purpose |
|---|---|
| `BIFROST_LLM_API_KEY` | Required: model requests through Bifrost. |
| `GITHUB_PAT` | Optional: direct repository reads and cache refresh; use an appropriately scoped read token. |
| `BIFROST_GITHUB_MCP_API_KEY`, `BIFROST_SOURCEBOT_MCP_API_KEY` | Optional GitHub MCP and Sourcebot access. |
| `BIFROST_HARNESS_MCP_API_KEY`, `BIFROST_EKS_MCP_API_KEY` | Optional pipeline history and live Kubernetes reads. |
| `LAUNCHDARKLY_SERVICE_TOKEN` | Optional read-only LaunchDarkly API access. |
| `CORALOGIX_NONPROD_MCP_API_KEY`, `CORALOGIX_PROD_MCP_API_KEY` | Optional nonprod and prod logs/PromQL. |
| `BIFROST_ROVO_MCP_JIRA_API_KEY`, `BIFROST_ROVO_MCP_CONFLUENCE_API_KEY` | Optional Jira and Confluence reads. |
| `SLACK_MCP_TOKEN` | Optional Slack search and link/thread reads. |
| `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN` | Optional Slack bot; also set `ENABLE_SLACK: true` in YAML. See [Slack setup](docs/slack-setup.md). |
| `HIVE_CDN_PROD_SGP`, `HIVE_CDN_PROD_MENA`, `HIVE_CDN_DEV`, `HIVE_CDN_QA`, `HIVE_CDN_PP`, `HIVE_CDN_LOAD` | Optional GQL Hive schema reads. |
| `CORE_ONCALL_AGENT_DB_PASSWORD` | Required only when connecting to the configured PP database. |
| `POSTGRES_PASSWORD` | Optional local Compose PostgreSQL password. |
| `NATIVE_SQL_PASSWORD` | Optional password when a read-only SQL source is configured. |

`DATABASE_ENABLED: false` requires no database credentials. Never add real credentials to YAML, the Docker image, or Git.

## Playground and learning review

- **Playground:** `/playground`. CORE assigns agent roles automatically for each query. Submit a query, follow up in the same thread, and inspect progress and run details.
- **Learning review:** `/learnings/review`. Browse domain-learning statuses, create a rough note, refine it with read-only sources, and separately approve or reject it. Approved entries can inform later investigations.
- **Tool ranker:** `/tool-recommender` previews the team-shared online next-tool ranker and its learned weights. Task and recent-outcome features still shape each recommendation.
- **Tool guidance:** `/tool-guidance` lets you select an MCP/source and tool to inspect concise, cross-team guidance. It evolves from calls linked to useful findings and from failures, with observation counts and input/response patterns visible for inspection.
- **URL evidence:** `fetch_urls` can use a URL supplied by the user, returned by a mapped API, or cited in an approved learning. Hotstar, `hotstar-labs.com`, and `hotstar-prod.com` domains are enabled. Secret parts of standalone user URLs are replaced by local references before model calls; the pod resolves the references when fetching. Curl commands supplied directly or found in fetched page text are indexed locally, but fetching a page does not execute its commands. Replay still uses the bounded curl parser and allowed Hotstar domains. At runtime, secret values are held in the request-scoped scratchpad for tool use and are cleared when the query finishes. Model-visible curl inputs/outputs use `{{secret:key}}` references; persisted curl summaries replace those references with `[redacted]`. Existing durable job inputs and saved conversation messages can retain the original user text under their existing TTLs, and audit rows retain the question for 14 days. Execution status, selected response headers (`content-type`, `date`, request/correlation IDs, `traceparent`, and upstream service time), and up to 250 characters of a redacted text/JSON response are added to the existing shared findings note so other agents and restored Playground threads can reuse the evidence. The aggregate keeps at most eight recent curl exchanges and is capped at 4 KB. Persisted excerpts also mask common personal-data JSON fields (email, phone, user/device IDs, user segments, location fields, MAC addresses, names, address, account number, and birth date) and literal email addresses. Saved conversation notes keep the existing sliding 30-day default TTL (`PLAYGROUND_CONVERSATION_TTL_SECONDS`), refreshed when the conversation is saved; no new database table or retention path is added. Durable learnings can preserve verified endpoints that return reusable debugging information, such as errors, logs, traces, runtime configuration or state, dependency health, and build/version metadata, along with when to fetch them and how to interpret their fields and limits.
- **Graphs:** `/learnings/graph` switches between the learning graph and code index graph. The learning graph shows approved, evidence-checked facts with their citations. The code index graph is generated from cached repository source at a resolved commit, with file/symbol relationships and compact summaries from source docstrings and comments; it does not require learning approval. Both views support search, filtering, selection, drag, and zoom.
- If the review page reports database disabled, enable/configure PostgreSQL and restart the service.

## Agent evaluations

The golden-query runner checks live `/query` responses against expected phrases in
`evals/cases.jsonl`. GitHub Actions runs it weekly on Mondays at 02:00 UTC and after each PR merge to
`master`. Production images expose their baked source SHA at `/version`. After a merge, the
workflow checks preprod once per minute for up to 15 checks (15 minutes), and only runs evals
after the merged commit is reported and `/readyz` succeeds. Scheduled and manual runs check
readiness before querying preprod. Run the runner locally against a local or deployed instance with:

```bash
python evals/run.py --base-url http://localhost:8080
```

The rollout and memory case checks successful Harness and Coralogix calls and a completed
CORE check-in while the assigned task is active. To test final reconciliation after the
research budget is exhausted, run the isolated live-clock eval in the local agent container:

```bash
podman compose -f compose.yaml -f compose.playground.yaml exec -T agent python - < evals/post_budget_collation.py
```

Eval requests use the deployment's configured model and tools, so this workflow is separate
from PR checks and can incur model/API usage. Local image builds report `unknown` unless
`SERVICE_COMMIT_SHA` is provided as a Docker build argument.

## Charles session and protobuf support

The read-only MCP attachment reader accepts native `.chls` sessions. It converts them with the Charles CLI included in the application images, then produces a bounded text summary with transaction metadata and readable bodies. Protobuf request and response bodies are decoded from the bundled descriptors for `hs-core-api-go` and `hs-core-ui-models-go`. The decoder uses declared message metadata when present, otherwise resolves types from the request path, method, and API version; ambiguous types are reported instead of guessed.

Refresh the descriptor bundle to the highest numbered `v0.0.N` release available for each module with Go installed and network access:

```bash
cd tools/proto_decoder
python3 update_bundle.py
```

Commit the updated `go.mod`, `go.sum`, `src/integrations/proto_descriptor_set.bin`, and `src/integrations/proto_descriptor_set.json` together. The manifest records exactly which versions the runtime bundle uses.

### Porting the agent roles to another team

Choose or create one team profile per service process. Set `AGENT_TEAM_CONTEXT_DIR` to its path **inside the agent container** and restart the service. For example, mount the directory read-only at `/app/team-context` and set `AGENT_TEAM_CONTEXT_DIR=/app/team-context`. With the existing Playground source mount, profiles under `src/team-context/` are visible at `/app/src/team-context`. The bundled Backend Foundations profile remains the default; `src/team-context/discovery-binders/` is an example focused profile with Discovery domain and Binder runtime roles.

| To change | Edit in the team profile |
| --- | --- |
| Ownership and routing descriptions seen by CORE | `catalog.json`, `core.md` and `core_role.md`. Keep `core` and the `{{architecture}}` marker. Profile roles must be members of the framework's supported `AgentRole` IDs. |
| A role’s service knowledge | Its role-named Markdown file, for example `deployment.md` for rollout conventions and Harness mappings. Topic subdirectories supply the on-demand references. Their `reference.json` files describe each tool and its source context. |
| Harness configuration repository and EKS region suffixes | `deployment.json` |
| Cluster and fleet topology shared by deployment and telemetry | `coralogix/topology.md` |
| Telemetry vocabulary and dashboard references | `coralogix.md` and `coralogix/`. The environment terms file supplies hints for preloading tools. |
| Shared source hints and repositories | `shared.md` and `repositories.json`. The latter defines role priorities, shared libraries, operational references and the scheduled cache refresh list. |
| Approved LaunchDarkly projects | `launchdarkly_projects.json`. Its keys drive both tool validation and prompt guidance. |
| Team-mapped HTTP APIs such as Gamepad | Supply `api_tools.yaml` in the custom profile. Copy `configs/api_tools.yaml` as a starting point or omit it to register no mapped APIs. |

The framework supplies the common EKS, Harness, Coralogix, LaunchDarkly and Atlassian investigation workflows. Keep service aliases, environment names and local exceptions in the profile. Configure connector endpoints and credentials separately in the deployment configuration. The profile reuses the existing agent and tool IDs.

### Discovery Binders example

The example profile separates `discovery_binders` (domain plugin code and query mapping) from `binder_runtime` (Page Compositor registry, plugin loading and invocation). It uses the Discovery implementation in `hs-core-widget-binder-query` and adds a profile-backed `read_discovery_binder_context` tool. To run that profile, configure `AGENT_TEAM_CONTEXT_DIR=/app/src/team-context/discovery-binders` for that service process. Do not enable the bundled profile and this profile in the same process: the environment variable selects one profile at startup.

To add another domain, add its role ID to `AgentRole`, author role descriptions and profile-specific role files, then include it in that profile's catalog and repository map. Use a separate service instance and profile directory to preserve independent routing, prompts, credentials and Slack identity.
