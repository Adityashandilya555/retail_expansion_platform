#!/usr/bin/env bash
# Start a local client over with no cases (#187): every process instance in its engine, running
# and finished, and the vault's cases, files rows and case-code counters. Releases, users and the
# draft stay. Local hosts only; asks first unless --yes.
#
#   scripts/reset-local.sh [pilot-local|qsr-local] [--yes]
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
if [[ -f .env ]]; then set -a; . ./.env; set +a; fi
exec uv run --no-build python scripts/reset_local.py "$@"
