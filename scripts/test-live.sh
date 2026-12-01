#!/usr/bin/env bash
# Send real email from the local demo database. Run scripts/setup.sh first.
# Required: LETTERMINT_LIVE_TOKEN, LETTERMINT_LIVE_FROM, LETTERMINT_LIVE_TO.
# Optional: LETTERMINT_LIVE_API_URL, LETTERMINT_LIVE_ROUTE, LETTERMINT_LIVE_BROADCAST_ROUTE.
set -euo pipefail
cd "$(dirname "$0")/.."
export ODOO_MAJOR="${1:-19}"
: "${LETTERMINT_LIVE_TOKEN:?Set LETTERMINT_LIVE_TOKEN}"
: "${LETTERMINT_LIVE_FROM:?Set LETTERMINT_LIVE_FROM}"
: "${LETTERMINT_LIVE_TO:?Set LETTERMINT_LIVE_TO}"
python3 scripts/stage.py "$ODOO_MAJOR" >/dev/null
docker compose run --rm -T --no-deps \
  -e LETTERMINT_LIVE_TOKEN -e LETTERMINT_LIVE_FROM -e LETTERMINT_LIVE_TO \
  -e LETTERMINT_LIVE_API_URL -e LETTERMINT_LIVE_ROUTE -e LETTERMINT_LIVE_BROADCAST_ROUTE \
  odoo odoo shell -d lettermint_demo --no-http --max-cron-threads=0 < scripts/check_live.py
