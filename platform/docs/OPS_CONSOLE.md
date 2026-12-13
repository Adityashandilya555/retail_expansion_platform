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
  - `OPS_ENGINES`: `slug=operaton-<slug>.railway.internal:8080`, one per client (`OPS_ENGINE_SCHEME`:
    `http` by default, as the engines serve no TLS and the private network carries it; or `https`). Each
    becomes a neo backend `/engines/<slug>`, which nginx proxies on the private network
    (`/engines/<slug>/engine-rest/…` → the engine's `/engine-rest/…`). The engines stay private,
    and there is no CORS to open on them.
  - `OPS_ALLOW`: the CIDRs that may reach the console. Everyone else gets 403. Without it the
    container stops.
  - `PORT`: set by Railway.
- Neo runs in basic-auth mode: each ops person signs in to each engine with their own account.
  OAuth2 (PKCE) through an IdP can replace this later.

## Accounts
Each ops person gets `ops-<handle>` in `operaton-admin` on every engine, created with the service
account's credentials from the registry:

```bash
OPS_ACCOUNT_PASSWORD='…' uv run zm-worker ops-account asha --all
uv run zm-worker ops-account asha --client pilot --remove
```

Needs `PLATFORM_DATABASE_URL` and `SECRETS_ENCRYPTION_KEY`. Running it again resets the password
and adds no second membership. The password is read from the environment for that run only, and
is never logged or stored. Give each new client's engine the accounts once it is ready.

**Never sign in to neo as `zm-service`.** Operaton's login delay is per user, so a typo would lock
the API out of that engine.

## Deploying (HUMAN, Adi's go-ahead: creates a cloud service)
1. Railway → the platform project → New service → GitHub repo, config file
   `platform/infra/ops-console/railway.json`.
2. Variables: `OPS_ENGINES` (one pair per ready client: the registry's `operaton_url` host and
   port) and `OPS_ALLOW` (the ops team's addresses).
3. Settings → Networking → generate a domain. Check that `/health` answers 200 from anywhere and
   that `/` answers 403 from outside `OPS_ALLOW`.
4. Run `zm-worker ops-account <handle> --all` for each ops person.
5. A new client: add its pair to `OPS_ENGINES` and redeploy, then run step 4 with
   `--client <slug>`.

## Migrations
Neo's Migrations page is for **inspecting** batches and instance versions. Live changes (§11) go
through the platform's own migration flow, so the release records stay right. Drive a migration
from neo only when that flow can't, and record it on the client's issue.
