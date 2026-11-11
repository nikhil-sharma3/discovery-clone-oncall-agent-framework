#!/bin/bash
set -e

echo "[$(date -u '+%Y-%m-%d %H:%M:%S UTC')] Starting Core On-call Agent..."
exec python -m src.app
