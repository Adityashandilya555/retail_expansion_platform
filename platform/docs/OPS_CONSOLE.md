# Ops console (#87)

Operaton's **webapps-neo** (Dashboard, Processes, Deployments, Migrations, Batches, Decisions,
Admin), for **our ops team only**: incidents, stuck instances, failed jobs and deployments on every
client engine. Client engines stay REST-only (`run.sh --rest`; `infra/operaton/tests/test_image.py`
asserts `GET /` is 404 there). Clients never see this console (PRODUCT.md). The owner console
keeps counts and status (#47); deep inspection happens here.

## How it is built
- `platform/infra/ops-console/Dockerfile` builds neo from this fork's `webapps-neo/frontend` (the
  Operaton release the fork is on) and serves it from nginx. Build context: the repo root.
- At start `render.sh` writes the nginx server and neo's `config.json` from:
  - `OPS_ENGINES`: `slug=operaton-<slug>.railway.internal:8080`, one per client. Each
    becomes a neo backend `/engines/<slug>`, which nginx proxies on the private network
    (`/engines/<slug>/engine-rest/…` → the engine's `/engine-rest/…`). The engines stay private,
    and there is no CORS to open on them.
  - `OPS_ENGINE_SCHEME`: `http` by default (the engines serve no TLS, and Railway's private network
    carries the traffic), or `https`.
  - `OPS_ALLOW`: the CIDRs that may reach the console. Everyone else gets 403. Without it, or with
    a `/0`, the container stops.
  - `OPS_EDGE`: the proxy in front of the console, Railway's edge (`100.64.0.0/10`) by default.
    nginx sees that proxy as the peer of every request, so it takes the visitor's address from the
    `X-Real-IP` header Railway's edge sets, and only when the peer is in this range. Railway
    doesn't document the range. If it changes, the console shuts (403 for everyone) and never
    opens: see "Everyone gets 403" below.
  - `PORT`: set by Railway.
- Neo runs in basic-auth mode: each ops person signs in to each engine with their own account.
  Reloading the page signs them out (neo keeps the password in the tab's memory only). OAuth2
  (PKCE) through an IdP can replace this later.
- nginx runs without root, and both base images are pinned by digest.
- Tests: `infra/ops-console/tests/` (`test_console.py` runs the image's nginx against the local
  engine). To build the whole image: `docker build -f platform/infra/ops-console/Dockerfile .`
  at the repo root.

## Accounts
Each ops person gets `ops-<handle>` in `operaton-admin` on every engine, created with the service
account's credentials from the registry. Run it inside the worker service, which reaches
`operaton-<slug>.railway.internal` and already has `PLATFORM_DATABASE_URL` and
`SECRETS_ENCRYPTION_KEY`:

```bash
railway ssh --service worker --environment test     # or production
read -rs OPS_ACCOUNT_PASSWORD && export OPS_ACCOUNT_PASSWORD    # typed, so not in the shell history
python -m zm_worker ops-account asha --all
unset OPS_ACCOUNT_PASSWORD
python -m zm_worker ops-account asha --all --remove     # someone left
```

Running it again resets the password and adds no second membership. The password is read from the
environment for that run only, and is never logged or stored. Give each new client's engine the
accounts once it is ready.

`--remove` covers every client that has an engine, suspended and failed ones too, and exits 1 if
it couldn't reach one: run it again when that engine is back. A deprovisioned client's engine no
longer exists, so its line can be ignored.

**Never sign in to neo as `zm-service`.** Operaton's login delay is per user, so a typo would lock
the API out of that engine.

## Deploying (HUMAN, Adi's go-ahead: creates a cloud service)
New Railway services can't use a `railway.json` any more, and this one isn't in
`.railway/railway.ts`, whose `config apply` would create it in both environments. So it is set up
by hand:
1. Railway → `zm-platform` → the environment → New → GitHub Repo → this repo, with that
   environment's branch (`main` for test, `release` for production). Name it `ops-console` and
   leave **Root Directory empty**: the build needs `webapps-neo/` as well as `platform/`.
2. Variables:
   - `RAILWAY_DOCKERFILE_PATH` = `platform/infra/ops-console/Dockerfile`;
   - `OPS_ENGINES`: one pair per ready client, the host and port of the registry's `operaton_url`;
   - `OPS_ALLOW`: the ops team's public addresses.
3. Settings → Deploy → Healthcheck Path `/health`. Settings → Build → Watch Paths
   `/platform/infra/ops-console/**` and `/webapps-neo/frontend/**`.
4. Settings → Networking → generate a domain, then check the gate before giving out accounts:
   - from outside `OPS_ALLOW`, `/health` answers 200 and `/` answers 403;
   - from outside, `curl -H 'X-Real-IP: <an allowed address>' https://<domain>/` **still answers
     403** (Railway's edge should replace the header). If it answers 200, take the domain away: anyone
     could claim an allowed address;
   - from inside, `/` shows the login page.
5. Run `ops-account <handle> --all` for each ops person (above).
6. A new client: add its pair to `OPS_ENGINES` and redeploy, then run step 5 with
   `--client <slug>`.

### Everyone gets 403
The service's log shows each request as `<visitor> (via <peer>)`. When both are the same address,
nginx didn't trust the peer: set `OPS_EDGE` to a range that holds it, and repeat the checks of
step 4. When they differ, the visitor isn't in `OPS_ALLOW`.

## Migrations
Neo's Migrations page is for **inspecting** batches and instance versions. Live changes (§11) go
through the platform's own migration flow, so the release records stay right. Drive a migration
from neo only when that flow can't, and record it on the client's issue.
