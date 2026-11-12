#!/bin/sh
set -eu

# Environment variables are supplied by the deployment (including Vault).
# No .env creation or secret-file copying is needed inside the image.
if [ "$#" -eq 0 ]; then
    set -- python -m src.app
fi
exec "$@"
