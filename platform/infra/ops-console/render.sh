#!/bin/sh
# Writes the ops console's nginx server and neo's config.json from the environment (#87):
#   OPS_ENGINES  slug=host:port pairs, space- or comma-separated, one per client engine (on
#                Railway's private network, e.g. pilot=operaton-pilot.railway.internal:8080)
#   OPS_ENGINE_SCHEME  how nginx reaches them: http (the default; the private network carries it
#                encrypted between services, and engines serve no TLS) or https
#   OPS_ALLOW    CIDRs (or addresses) that may reach the console; everyone else gets 403. Required:
#                the console is for our ops team only and is never left open.
#   OPS_EDGE     CIDRs of the proxy in front, whose X-Real-IP is the visitor's address. Railway's
#                edge by default. From any other peer the header is ignored, so nobody can claim an
#                allowed address, and a wrong OPS_EDGE shuts the console instead of opening it.
#   PORT         where nginx listens (Railway sets it); 8080 by default
# Each engine is proxied at /engines/<slug>/engine-rest/ and resolved per request, so an engine
# that is down or not yet deployed doesn't stop the console. Paths can be moved for tests:
# CONF_DIR, RESOLV_CONF.
set -eu

CONF_DIR="${CONF_DIR:-/etc/nginx/conf.d}"
RESOLV_CONF="${RESOLV_CONF:-/etc/resolv.conf}"
PORT="${PORT:-8080}"
OPS_EDGE="${OPS_EDGE:-100.64.0.0/10}"

fail() {
  echo "ops-console: $*" >&2
  exit 1
}

[ -n "${OPS_ALLOW:-}" ] || fail "set OPS_ALLOW (the CIDRs that may reach the console); it is never left open"
[ -n "${OPS_ENGINES:-}" ] || fail "set OPS_ENGINES (slug=operaton-<slug>.railway.internal:8080, one per client)"
SCHEME="${OPS_ENGINE_SCHEME:-http}"
case "$SCHEME" in http | https) ;; *) fail "OPS_ENGINE_SCHEME must be http or https, not '$SCHEME'" ;; esac
case "$PORT" in *[!0-9]*) fail "PORT must be a number, not '$PORT'" ;; esac

# cidrs NAME VALUE DIRECTIVE: one nginx line per address; a /0 is every address, i.e. no list
cidrs() {
  for cidr in $(echo "$2" | tr ',' ' '); do
    echo "$cidr" | grep -Eq '^([0-9.]+|[0-9A-Fa-f:]+)(/[0-9]{1,3})?$' || fail "$1: '$cidr' is not an address or CIDR"
    case "$cidr" in */0 | */00 | */000) fail "$1: '$cidr' is every address" ;; esac
    echo "    $3 $cidr;"
  done
}
allow=$(cidrs OPS_ALLOW "$OPS_ALLOW" allow)
edge=$(cidrs OPS_EDGE "$OPS_EDGE" set_real_ip_from)
[ -n "$allow" ] || fail "OPS_ALLOW holds no address"

# Railway's private DNS (IPv6 there) resolves *.railway.internal; nginx needs it named to resolve
# an engine per request
ns=$(awk '/^nameserver/ { print $2; exit }' "$RESOLV_CONF" 2>/dev/null || true)
[ -n "$ns" ] || fail "no nameserver in $RESOLV_CONF"
case "$ns" in *:*) ns="[$ns]" ;; esac

locations=""
backends=""
seen=" "
for pair in $(echo "$OPS_ENGINES" | tr ',' ' '); do
  slug="${pair%%=*}"
  address="${pair#*=}"
  [ "$slug" != "$pair" ] || fail "OPS_ENGINES: '$pair' is not slug=host:port"
  echo "$slug" | grep -Eq '^[a-z0-9][a-z0-9-]{0,62}$' || fail "OPS_ENGINES: '$slug' is not a client slug"
  echo "$address" | grep -Eq '^[A-Za-z0-9.-]+(:[0-9]{1,5})?$' || fail "OPS_ENGINES: '$address' must be host[:port], with no scheme or path"
  case "$seen" in *" $slug "*) fail "OPS_ENGINES: '$slug' is listed twice" ;; esac
  seen="$seen$slug "
  locations="$locations
    location ^~ /engines/$slug/engine-rest/ {
        set \$engine $SCHEME://$address;
        rewrite ^/engines/$slug/(.*)\$ /\$1 break;
        proxy_pass \$engine;
        proxy_set_header Host \$proxy_host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
"
  backends="$backends${backends:+, }{\"name\": \"$slug\", \"url\": \"/engines/$slug\"}"
done

mkdir -p "$CONF_DIR"
cat > "$CONF_DIR/ops-console.conf" <<CONF
# written by render.sh at container start (#87); don't edit in the image
log_format ops '\$remote_addr (via \$realip_remote_addr) [\$time_local] "\$request" \$status';
server {
    access_log /dev/stdout ops;
    listen $PORT;
    listen [::]:$PORT;
    resolver $ns valid=30s ipv6=on;
    add_header X-Frame-Options DENY always;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;

    location = /health {  # Railway's health check, from outside the allowlist; says nothing else
        allow all;
        access_log off;
        return 200 "ok\n";
    }

    real_ip_header X-Real-IP;
$edge
$allow
    deny all;

    root /var/www/html;
    location / {
        try_files \$uri \$uri/ /index.html;
    }
    location ~ /config\.json\$ {  # neo asks beside the page it is on: /processes/config.json too
        root $CONF_DIR;
        try_files /config.json =404;
        expires -1;  # a changed OPS_ENGINES shows on the next load
    }
$locations}
CONF

cat > "$CONF_DIR/config.json" <<JSON
{
  "backends": [$backends],
  "authMode": "basic"
}
JSON
echo "ops-console: $(echo "$seen" | wc -w | tr -d ' ') engine(s), allowlist set, listening on $PORT"
