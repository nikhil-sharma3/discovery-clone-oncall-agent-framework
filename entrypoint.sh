#!/bin/sh
set -eu

# Environment variables are supplied by the deployment (including Vault).
# No .env creation or secret-file copying is needed inside the image.
if [ "$#" -eq 0 ]; then
    set -- python -m src.app
fi

if [ "${PYTHON_WORKER_ENABLED:-}" != "true" ]; then
    exec "$@"
fi

# Keep arbitrary generated Python in its own unprivileged UID even though it
# shares the application container. It receives no application environment.
# A tmpfs mount can hide the worker-owned directory from the image.
if [ "$(stat -c %u:%g /work)" != "1001:1001" ]; then
    chown 1001:1001 /work
fi
setpriv --reuid=1001 --regid=1001 --clear-groups --no-new-privs \
    /usr/bin/env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    python -I -S /app/python-worker/server.py &
worker_pid=$!

# Do not start the app until the loopback worker is ready.
attempt=0
until python -c "import socket; socket.create_connection(('127.0.0.1', 8081), 1).close()" \
    >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 50 ] || ! kill -0 "$worker_pid" 2>/dev/null; then
        kill "$worker_pid" 2>/dev/null || true
        wait "$worker_pid" 2>/dev/null || true
        echo "Python worker failed to start on loopback port 8081" >&2
        exit 1
    fi
    sleep 0.1
done

setpriv --reuid=1000 --regid=1000 --clear-groups --no-new-privs "$@" &
app_pid=$!

stopping=0
stop_children() {
    stopping=1
    kill -TERM "$app_pid" 2>/dev/null || true
}
trap stop_children INT TERM

set +e
wait "$app_pid"
status=$?
if [ "$stopping" -eq 1 ]; then
    # Wait for src.app to finish atexit cleanup (MCP clients, background indexer)
    # after SIGTERM interrupted the first wait.
    wait "$app_pid"
    status=$?
fi
set -e
kill -TERM "$worker_pid" 2>/dev/null || true
wait "$worker_pid" 2>/dev/null || true
exit "$status"
