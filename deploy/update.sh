#!/usr/bin/env bash
# Update Farsight on the server: pull, install, restart, health check; roll back on failure.
# Usage: ~/farsight/deploy/update.sh [branch]   (default: main)
set -euo pipefail
ROOT=$HOME/farsight
BRANCH=${1:-main}
cd "$ROOT"
prev=$(git rev-parse HEAD)
git fetch -q origin "$BRANCH"
git checkout -q "$BRANCH"
git merge -q --ff-only "origin/$BRANCH"
new=$(git rev-parse HEAD)
echo "farsight: $prev -> $new"

install_and_check() {
    "$ROOT/venv/bin/pip" install -q --disable-pip-version-check "$ROOT/client" "$ROOT/backend"
    sudo systemctl restart farsight-backend
    for i in $(seq 1 20); do
        sleep 1
        if curl -fsS -m 3 -H "Authorization: Bearer $(cat "$HOME/farsight-secrets/admin.token")" \
                http://127.0.0.1/api/health >/dev/null; then
            return 0
        fi
    done
    return 1
}

if install_and_check; then
    echo "farsight: healthy on $(git rev-parse --short HEAD)"
else
    echo "farsight: health check FAILED, rolling back to $prev" >&2
    git checkout -q "$prev"
    install_and_check && echo "farsight: rolled back to $(git rev-parse --short HEAD)" >&2
    exit 1
fi
