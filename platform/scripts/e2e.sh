#!/usr/bin/env bash
# The browser end-to-end suite (#57, S2-16): Playwright drives the client app for both local
# clients, pilot-local (Matrix Retail) and qsr-local (QSR). Run scripts/dev-up.sh first.
#
#   scripts/e2e.sh                       set up, then run every spec
#   scripts/e2e.sh --project qsr         Playwright's own arguments pass through
#   E2E_API_PORT=8010 E2E_WEB_PORT=5190 scripts/e2e.sh
#
# Refuses to run unless the database and engines are on this machine (local_env.py check). Setup
# is idempotent and changes nobody else's data: migrates the control plane, syncs templates,
# registers both clients (provision-local, as local-run.sh and the isolation suite do; a client's
# Storage is kept), publishes a client's draft only when it has no release yet, and gives the
# suite's own users (*@e2e.test) fresh passwords in e2e/.auth/users.json (gitignored, mode 600).
# Every run starts new cases; nothing is reset. Playwright then starts the API on this host and
# the client app on the two ports above.
set -euo pipefail
cd "$(dirname "$0")/.."

die() { echo "e2e: $*" >&2; exit 1; }
for tool in uv node; do
  command -v "$tool" >/dev/null || die "missing: $tool (see README.md → Prerequisites)"
done
if command -v pnpm >/dev/null; then PNPM=pnpm; else PNPM="corepack pnpm"; fi
export PNPM

# ── environment: .env as local-run.sh fills it; the local stack's own defaults otherwise ─────
[[ -f .env ]] || { cp .env.example .env; echo "created .env from .env.example"; }
uv run --no-build python scripts/local_env.py fill
set -a
# shellcheck disable=SC1091
. ./.env
set +a
export ZM_ENGINE_DB_PASSWORD="${ZM_ENGINE_DB_PASSWORD:-zm-engine-local}"
export ZM_API_DB_PASSWORD="${ZM_API_DB_PASSWORD:-zm-api-local}"
export ZM_ADMIN_USER_PASSWORD="${ZM_ADMIN_USER_PASSWORD:-zm-local-only}"
export ZM_ISO_ENGINE_DB_PASSWORD="${ZM_ISO_ENGINE_DB_PASSWORD:-zm-engine-iso-local}"
export ZM_ISO_API_DB_PASSWORD="${ZM_ISO_API_DB_PASSWORD:-zm-api-iso-local}"
export ZM_ISO_ADMIN_USER_PASSWORD="${ZM_ISO_ADMIN_USER_PASSWORD:-zm-iso-local-only}"
# engines moved off 8080/8081 (OPERATON_PILOT_PORT / OPERATON_ISO_PORT, as dev-up.sh takes them) win
[[ -n "${OPERATON_PILOT_PORT:-}" ]] && OPERATON_URL="http://localhost:${OPERATON_PILOT_PORT}/engine-rest"
[[ -n "${OPERATON_ISO_PORT:-}" ]] && OPERATON_ISO_URL="http://localhost:${OPERATON_ISO_PORT}/engine-rest"
export OPERATON_URL="${OPERATON_URL:-http://localhost:8080/engine-rest}"
export OPERATON_ISO_URL="${OPERATON_ISO_URL:-http://localhost:8081/engine-rest}"
PILOT="${LOCAL_CLIENT_SLUG:-pilot-local}"
QSR="${LOCAL_ISO_CLIENT_SLUG:-qsr-local}"
export LOCAL_ISO_CLIENT_SLUG="$QSR"
uv run --no-build python scripts/local_env.py check || exit 1
# the isolation engine is this machine's too: the same check, its URL parsed (not globbed)
OPERATON_URL="$OPERATON_ISO_URL" uv run --no-build python scripts/local_env.py check \
  || die "OPERATON_ISO_URL isn't on this machine"

# ── setup ───────────────────────────────────────────────────────────────────────────────────
uv run --no-build alembic -c apps/api/alembic.ini -x db=platform upgrade head
uv run --no-build zm-api templates sync
uv run --no-build zm-worker provision-local "$PILOT" \
  --dsn "postgresql://postgres:postgres@localhost:54322/postgres" --operaton-url "$OPERATON_URL"
uv run --no-build zm-worker provision-local "$QSR" \
  --dsn "postgresql://postgres:postgres@localhost:${PG_ISO_PORT:-5434}/postgres" \
  --operaton-url "$OPERATON_ISO_URL" --template qsr
uv run --no-build zm-api drafts publish --client "$PILOT" --if-none --without-sandbox "local stack" \
  --pass-checks "local stack"
uv run --no-build zm-api drafts publish --client "$QSR" --if-none --without-sandbox "local stack" \
  --pass-checks "local stack"
uv run --no-build python scripts/e2e_users.py

# ── run ─────────────────────────────────────────────────────────────────────────────────────
$PNPM --filter @zm/e2e exec playwright test "$@"
