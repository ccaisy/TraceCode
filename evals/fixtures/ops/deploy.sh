#!/bin/sh
# Start the notes app behind the load balancer.
set -eu

PORT=8080
WORKERS=4

echo "starting notes on port $PORT with $WORKERS workers"
exec notes-server --port "$PORT" --workers "$WORKERS" --config config/app.toml
