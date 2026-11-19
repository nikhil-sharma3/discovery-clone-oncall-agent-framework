# In-container Python worker

The framework exposes `run_python` to CORE, every service agent, knowledge
agents, and verification. The tool calls a Python worker process inside the
same application container over loopback (`127.0.0.1:8081`). It is started by
the container entrypoint and is not exposed as a container or Kubernetes
service.

The application runs as UID 1000. The worker runs as UID 1001 with a clean
environment and no supplementary groups; submitted Python runs as a child of
that unprivileged worker. The worker has no application credentials, listens
only on loopback, and submitted code cannot open network sockets. Request files
are passed only when selected by filename and are written to a private,
per-execution temporary directory that is removed afterward.

Each call is limited to 64 KiB of code, 12 files, 5 MiB per file, 20 MiB total
input, 15 seconds, 512 MiB of address space, and 64 KiB of returned output per
stream. The worker uses Python's standard library. Its temporary work area is
size-limited and mounted with execution disabled in the local Compose setup.

## Local use

The worker is included in the application image and starts automatically:

```bash
podman compose -f compose.yaml -f compose.playground.yaml up --build
```

Ask an agent to analyze a file attached to the current Playground or Slack
request. It can call `run_python` with the exact filename, inspect the file in
its temporary working directory, then explain the result. Other registered
tools continue to use the framework's normal dispatch and collaboration flow.

## Kubernetes runtime

No sidecar or service is needed. The application container entrypoint must be
allowed to start as root long enough to launch the worker as UID 1001 and the
application as UID 1000. Both processes then run unprivileged. If the workload
enforces a non-root container entrypoint, its security context must be adjusted
for this UID drop. Preserve the `/work` size limit and no-exec mount in the
workload configuration.
