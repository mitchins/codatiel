#!/bin/sh
# Container entrypoint: never persists secrets.
# gh reads GH_TOKEN natively. The credential helper persists no token.
set -eu
# Credential helper reads the LIVE $GH_TOKEN on every git invocation, so
# hourly GitHub App installation-token rotation never breaks checkouts.
# Works for PATs and installation tokens alike; nothing is persisted.
git config --global credential.https://github.com.helper \
    '!f() { echo "username=x-access-token"; echo "password=$GH_TOKEN"; }; f' \
    2>/dev/null || true
case "$1" in
  poll) shift; exec python -m codatiel_i2.poller "$@" ;;
  dashboard-container)
    exec python -m uvicorn codatiel_i2.dashboard_app:container_app --factory --host 0.0.0.0 --port 8487 ;;
  *) exec codatiel-i2 "$@" ;;
esac
