#!/usr/bin/env bash
# Run Z-Matrix locally for testing in a browser (#187): the API on this host, the client app and
# the owner console, on ports you choose. Run scripts/dev-up.sh first (vaults, engines).
#
#   scripts/local-run.sh            first run: sets up pilot-local, then starts everything
#   scripts/local-run.sh --setup    set up again (idempotent), then start
#   API_PORT=8010 WEB_PORT=5180 CONSOLE_PORT=5181 scripts/local-run.sh
#
# Refuses to run unless .env says ENVIRONMENT=local and the database and engine are on this
# machine (scripts/local_env.py check). Setup (once, or with --setup): fills JWT_SECRET and
# SECRETS_ENCRYPTION_KEY in .env when empty, migrates the control plane, syncs templates,
# registers pilot-local with the Supabase CLI's Storage, publishes its draft if it has no
# release, creates the owner and seeds the demo users.
# New passwords go to .local-credentials (gitignored, mode 600), never to the terminal.
#
# The API runs on the host, not in compose's `api` container: provision-local seals localhost
# URLs that container can't reach, so a running `api` container is stopped. Use one host name,
# localhost, for every URL: the refresh cookie is SameSite=Strict and Secure, which Chrome and
# Firefox keep on http://localhost (Safari doesn't).
set -euo pipefail
cd "$(dirname "$0")/.."

API_PORT="${API_PORT:-8000}"
WEB_PORT="${WEB_PORT:-5173}"
CONSOLE_PORT="${CONSOLE_PORT:-5174}"
CREDENTIALS=.local-credentials
SETUP_DONE="# setup complete"
SLUG=pilot-local
OWNER_EMAIL="${LOCAL_OWNER_EMAIL:-owner@local.demo}"

# a value inside a curl config file's double quotes: backslash and quote escaped
curl_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
die() { echo "local-run: $*" >&2; exit 1; }
# a server listens on the port; with lsof it also names it (slim Linux images have no lsof)
listening() {
  owner=""
  if command -v lsof >/dev/null; then
    owner="$(lsof -nP -iTCP:"$1" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1}')"
    [[ -n "$owner" ]]
  else
    (: </dev/tcp/127.0.0.1/"$1") 2>/dev/null || (: </dev/tcp/::1/"$1") 2>/dev/null
  fi
}

for tool in uv docker node; do
  command -v "$tool" >/dev/null || die "missing: $tool (see README.md → Prerequisites)"
done
node_major="$(node -p 'process.versions.node.split(".")[0]')"
[[ "$node_major" -ge 22 ]] || die "Node $(node -v) is too old: the web apps need Node ≥ 22.12"
if command -v pnpm >/dev/null; then pnpm=(pnpm); else pnpm=(corepack pnpm); fi
if command -v supabase >/dev/null; then supabase=(supabase); else supabase=(npx -y supabase); fi

setup=false
case "${1:-}" in
  --setup) setup=true ;;
  # setup marks its end in the credentials file: one that failed halfway runs again
  "") grep -qx "$SETUP_DONE" "$CREDENTIALS" 2>/dev/null || setup=true ;;
  *) die "unknown argument $1 (only --setup)" ;;
esac

# ── .env: copied from the example once; the two local secrets generated when empty ──────────
[[ -f .env ]] || { cp .env.example .env; echo "created .env from .env.example"; }
uv run --no-build python scripts/local_env.py fill
set -a
# shellcheck disable=SC1091
. ./.env
set +a
# the local stack's own credentials when unset, exactly as dev-up.sh and docker-compose.yml set them
# (provision-local reads them; these are local-only defaults, never a deployed value)
export ZM_ENGINE_DB_PASSWORD="${ZM_ENGINE_DB_PASSWORD:-zm-engine-local}"
export ZM_API_DB_PASSWORD="${ZM_API_DB_PASSWORD:-zm-api-local}"
export ZM_ADMIN_USER_PASSWORD="${ZM_ADMIN_USER_PASSWORD:-zm-local-only}"
# an engine moved off 8080 (OPERATON_PILOT_PORT, as dev-up.sh takes it) wins over .env's URL
if [[ -n "${OPERATON_PILOT_PORT:-}" ]]; then
  OPERATON_URL="http://localhost:${OPERATON_PILOT_PORT}/engine-rest"
fi
export OPERATON_URL="${OPERATON_URL:-http://localhost:8080/engine-rest}"
export CORS_ALLOWED_ORIGINS="http://localhost:${WEB_PORT},http://localhost:${CONSOLE_PORT}"
export API_BASE_URL="http://localhost:${API_PORT}"
export CLIENT_APP_BASE_URL="http://localhost:${WEB_PORT}"
export CONSOLE_BASE_URL="http://localhost:${CONSOLE_PORT}"  # /mcp preview_link (#179)
# before anything touches a database, an engine or a container: this machine's stack only
uv run --no-build python scripts/local_env.py check || exit 1

# ── the stack from dev-up.sh must be up ─────────────────────────────────────────────────────
# the credentials go to curl on stdin (-K -), never on its command line where `ps` shows them
printf 'user = "%s:%s"\n' "$(curl_escape "${ZM_ADMIN_USER_ID:-zm-service}")" \
  "$(curl_escape "${ZM_ADMIN_USER_PASSWORD:-zm-local-only}")" \
  | curl -fsS -K - "$OPERATON_URL/version" -o /dev/null \
  || die "operaton-pilot isn't answering at $OPERATON_URL: run scripts/dev-up.sh first"
if docker compose ps --status running --services 2>/dev/null | grep -qx api; then
  echo "stopping compose's api container: the API runs on this host instead"
  docker compose stop api >/dev/null
fi
for port in "$API_PORT" "$WEB_PORT" "$CONSOLE_PORT"; do
  if listening "$port"; then
    die "port $port is taken${owner:+ ($owner)}; choose others with API_PORT, WEB_PORT, CONSOLE_PORT"
  fi
done

# ── setup ───────────────────────────────────────────────────────────────────────────────────
if $setup; then
  echo "setting up $SLUG …"
  # a setup that runs again drops the old marker and the header block an earlier run wrote, so a
  # run that fails halfway is never taken for a finished one
  if [[ -f "$CREDENTIALS" ]]; then
    sed -i.bak -e "/^$SETUP_DONE\$/d" -e '/^# Z-Matrix local sign-ins (/d' \
      -e '/^owner console  http/d' -e '/^client app     http/d' "$CREDENTIALS"
    rm -f "$CREDENTIALS.bak"
  fi
  if [[ -z "${LOCAL_STORAGE_SERVICE_KEY:-}" ]]; then
    LOCAL_STORAGE_SERVICE_KEY="$("${supabase[@]}" --workdir infra status -o env 2>/dev/null \
      | sed -n 's/^SERVICE_ROLE_KEY="\(.*\)"$/\1/p')"
  fi
  export LOCAL_STORAGE_URL="${LOCAL_STORAGE_URL:-http://127.0.0.1:54321}" LOCAL_STORAGE_SERVICE_KEY
  unset LOCAL_STORAGE_CONTAINER_URL  # the API runs on the host
  [[ -n "$LOCAL_STORAGE_SERVICE_KEY" ]] || die "no Storage key from supabase status: is the CLI stack up?"

  uv run --no-build alembic -c apps/api/alembic.ini -x db=platform upgrade head
  uv run --no-build zm-api templates sync
  uv run --no-build zm-worker provision-local "$SLUG" \
    --dsn postgresql://postgres:postgres@localhost:54322/postgres \
    --operaton-url "$OPERATON_URL"
  uv run --no-build zm-api drafts publish --client "$SLUG" --if-none --without-sandbox "local stack" \
    --pass-checks "local stack"

  # Every line is appended straight to the credentials file the moment it exists, so a setup
  # that fails later never loses a password (earlier runs' lines stay above).
  umask 077
  {
    echo "# Z-Matrix local sign-ins ($(date '+%Y-%m-%d %H:%M')). Gitignored: never commit or paste."
    echo "owner console  http://localhost:${CONSOLE_PORT}"
    echo "client app     http://localhost:${WEB_PORT}   workspace code: $(echo "$SLUG" | tr '[:lower:]' '[:upper:]')"
  } >>"$CREDENTIALS"
  chmod 600 "$CREDENTIALS"
  owner_password="$(uv run --no-build python -c 'import secrets; print(secrets.token_urlsafe(18))')"
  owner_err="$(mktemp)"
  if printf '%s\n' "$owner_password" \
    | uv run --no-build zm-api owners create --email "$OWNER_EMAIL" --name "Local owner" \
      --password-stdin >/dev/null 2>"$owner_err"; then
    printf 'owner\t%s\t%s\n' "$OWNER_EMAIL" "$owner_password" >>"$CREDENTIALS"
  elif grep -q "already exists" "$owner_err"; then
    printf 'owner\t%s\t(unchanged: see an earlier run above)\n' "$OWNER_EMAIL" >>"$CREDENTIALS"
  else
    cat "$owner_err" >&2; rm -f "$owner_err"; die "owner create failed"
  fi
  rm -f "$owner_err"
  unset owner_password
  uv run --no-build zm-api users seed --client "$SLUG" packages/templates/matrix-retail/demo-users.json \
    | sed 's/^/user\t/' >>"$CREDENTIALS"
  echo "$SETUP_DONE" >>"$CREDENTIALS"
  echo "sign-ins written to $CREDENTIALS"
fi

# ── run ─────────────────────────────────────────────────────────────────────────────────────
# only the three servers this script started are stopped (never its caller's process group),
# and the script's own exit status is kept
pids=()
stop() {
  local status=$?
  trap - EXIT INT TERM
  [[ ${#pids[@]} -gt 0 ]] && kill "${pids[@]}" 2>/dev/null
  wait 2>/dev/null
  exit "$status"
}
trap stop EXIT INT TERM
uv run --no-build uvicorn zm_api.main:app --host 127.0.0.1 --port "$API_PORT" --no-access-log &
api_pid=$!
pids+=("$api_pid")
VITE_API_BASE_URL="$API_BASE_URL" VITE_CONSOLE_URL="http://localhost:${CONSOLE_PORT}" "${pnpm[@]}" --filter @zm/web exec vite \
  --port "$WEB_PORT" --strictPort &
pids+=($!)
VITE_API_BASE_URL="$API_BASE_URL" VITE_WEB_URL="http://localhost:${WEB_PORT}" \
  "${pnpm[@]}" --filter @zm/console exec vite --port "$CONSOLE_PORT" --strictPort &
pids+=($!)

for _ in $(seq 60); do
  curl -fsS "$API_BASE_URL/healthz" >/dev/null 2>&1 && break
  kill -0 "$api_pid" 2>/dev/null || die "the API exited while starting (its log is above)"
  sleep 1
done
curl -fsS "$API_BASE_URL/healthz" -o /dev/null || die "the API didn't start (its log is above)"
cat <<URLS

Z-Matrix is running (Ctrl-C stops all three):
  client app     http://localhost:${WEB_PORT}      workspace code $(echo "$SLUG" | tr '[:lower:]' '[:upper:]')
  owner console  http://localhost:${CONSOLE_PORT}
  api            ${API_BASE_URL}/healthz
Sign-ins: ${CREDENTIALS}. Start over with no cases: scripts/reset-local.sh
URLS
# bash 3.2 has no `wait -n`: poll the three pids; one that is gone stops the others
names=(api web console)
while true; do
  for i in 0 1 2; do
    if ! kill -0 "${pids[$i]}" 2>/dev/null; then
      echo "local-run: ${names[$i]} exited; stopping the rest" >&2
      exit 1
    fi
  done
  sleep 2
done
