#!/usr/bin/env bash
# Run the guided setup against a real Lettermint team. Run scripts/setup.sh first.
# Required: LETTERMINT_LIVE_SETUP_TOKEN, LETTERMINT_LIVE_PROJECT, LETTERMINT_LIVE_FROM,
# LETTERMINT_LIVE_TO. Optional: LETTERMINT_LIVE_API_URL, LETTERMINT_LIVE_BASE_URL.
set -euo pipefail
cd "$(dirname "$0")/.."
export ODOO_MAJOR="${1:-19}"
: "${LETTERMINT_LIVE_SETUP_TOKEN:?Set LETTERMINT_LIVE_SETUP_TOKEN}"
: "${LETTERMINT_LIVE_PROJECT:?Set LETTERMINT_LIVE_PROJECT}"
: "${LETTERMINT_LIVE_FROM:?Set LETTERMINT_LIVE_FROM}"
: "${LETTERMINT_LIVE_TO:?Set LETTERMINT_LIVE_TO}"
python3 scripts/stage.py "$ODOO_MAJOR" >/dev/null
docker compose run --rm -T --no-deps \
  -e LETTERMINT_LIVE_SETUP_TOKEN -e LETTERMINT_LIVE_PROJECT -e LETTERMINT_LIVE_FROM \
  -e LETTERMINT_LIVE_TO -e LETTERMINT_LIVE_API_URL -e LETTERMINT_LIVE_BASE_URL \
  odoo odoo shell -d lettermint_demo --no-http --max-cron-threads=0 < scripts/check_live_setup.py
