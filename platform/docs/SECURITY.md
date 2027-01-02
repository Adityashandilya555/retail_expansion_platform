# Security (S2-18, #58)

Where every secret lives, who reads it, and how to rotate it, plus the recurring Data API check and the backup drill. **Do all of this before any real client data.** Secrets are typed into dashboards by a person, never into git, issues, PRs or chat. Test and production share nothing (`docs/ENVIRONMENTS.md`): every secret below exists once per environment.

## Where every secret lives

### Railway (`zm-platform`, per environment)
| Variable | Service | Read by | Rotate |
|---|---|---|---|
| `SECRETS_ENCRYPTION_KEY` | api, worker | api: opens a client's registry row (vault DSN, service account, Storage key); worker: provisioning, reconciler, invites, `vault-migrate --ready`, `compat-live`, rotation, `reseal` | [Sealing key](#sealing-key-secrets_encryption_key). Keep a copy in the password manager: losing it loses every client's secrets |
| `SECRETS_ENCRYPTION_KEY_PREVIOUS` | api, worker | the same, only during a key rotation | removed at the end of one |
| `JWT_SECRET` | api | api: signs and checks access tokens | `openssl rand -hex 32`, set it, redeploy api: everyone signs in again |
| `PLATFORM_DATABASE_URL` | api, worker | the control plane (registry, owners, provisioning queue) | follow-up (Supabase database passwords are out of scope here) |
| `SUPABASE_ACCESS_TOKEN` | worker | provisioning, deprovisioning, `check-exposure`, `history-size` (disk size only, `GET /v1/projects/{ref}/config/disk/util`) | supabase.com → Account → Access Tokens: create, set, then revoke the old one. Test and production share the org token (D16) |
| `SUPABASE_PLATFORM_SERVICE_ROLE_KEY` | listed in `.env.example` | no code reads it | delete it wherever it is set; a follow-up if something starts needing it |
| `RAILWAY_API_TOKEN` | worker | provisioning, rotation's variable update | Railway → Project → Settings → Tokens: create, set, delete the old one. A project token works in its own environment only |
| `ANTHROPIC_API_KEY` | api | the agent loop | console.anthropic.com → API keys: create, set, revoke |
| `RESEND_API_KEY` | worker | invite emails, `email` connector steps (#245) | resend.com → API Keys: create, set, revoke |
| `DB_PASSWORD`, `ZM_ADMIN_USER_PASSWORD` | each `operaton-<slug>` | the client's engine | copies of the sealed `zm_engine_password` and `service_account_password`, set by the worker (rotation below) |
| `DB_CA_CERT` | each `operaton-<slug>` | the client's engine: the authority its database's certificate must come from | not a secret; set by the worker ([Database connections](#database-connections-tls)) |

### Sealed registry (`platform.clients.secrets`, Fernet JSON per client)
| Key | What | Read by |
|---|---|---|
| `db_password` | the client project's `postgres` password (cloud) | worker: vault migrations |
| `zm_api_password`, `zm_engine_password` | the vault roles' passwords (cloud) | worker: vault migrations (they reset the roles to these), `operaton_service` (`DB_PASSWORD`) |
| `zm_api_dsn` | the API's DSN into the vault | api, worker (seed draft, reconciler, invites, `compat-live`) |
| `service_role_key` | the client project's secret key | api: Storage; worker: the bucket step |
| `service_account_password` | Operaton `zm-service` | api: every engine call; worker: `operaton_health`, reconciler |
| `service_account_password_next` | a rotation's new password, only while one is unfinished | `rotate-service-account` |
| `supabase_ref`, `pooler_host`, `project_name`, `storage_url`, `storage_public_url`, `deploy_pending` | not secrets, kept readable in errors | worker, api |

Each client's vault also seals each **webhook secret** (`app.event_secrets`, issue 244): `reseal` moves them too, client by client, after the registry (a client whose vault it can't reach or whose secret neither key opens is named, and the command exits 1). One that no longer opens shows as "Not set" in the console, and its webhook refuses deliveries (401) until the owner sets it again.

It also seals each **connection** (`app.connections`, #245): the URL and secret an `http_post` step sends with, named by the workflow and set only in the owner console. `reseal` moves them with the webhook secrets. One that no longer opens shows as "Not set up", and its steps wait under Needs attention until the owner sets it again. An owner's **Test** (#533) sends a signed `HEAD` with no body through the same guard as the steps (`zm_api.outbound`: public addresses only, no redirects); only the time and the status in our own words are kept, never the answer, the address or the secret. To rotate one, use **Replace** in the console, then change the secret on the other side: a request sent in between is refused and can be retried.

The registry also seals each owner's **authenticator secret** (`platform.owners.step_secret`, #727): `reseal` moves it with the clients' secrets. One that neither key opens is named by the owner's id, and the command exits 1: a colleague takes their second step off on Our team, and they set up a new one. A mail's link token (`platform.owner_mail.sealed`) lives an hour and isn't moved.

Each client's vault also seals each **unsent invite token** (`app.invites.sealed`) until the worker emails it. `reseal` doesn't touch them: one sealed under a key that is gone is counted `unsent`, and the person is invited again.

### Vercel and GitHub
- **Vercel** (`zm-web`, `zm-console`): only `VITE_*`, which reach the browser by design (`VITE_API_BASE_URL`, `VITE_WEB_URL`, `VITE_SENTRY_DSN`). No secrets.
- **GitHub**: repo secrets `SONAR_TOKEN` (CI) and `VERCEL_TOKEN` (`zm-web-deploy.yml`; can deploy both web apps, so scope it to the team and give it an expiry date). Environment `zm-test` (the exposure check below): `PLATFORM_DATABASE_URL`, `SUPABASE_ACCESS_TOKEN`.

### Logs
The API and the worker write the same JSON lines (`zm_api.logs`), and send the same errors to Sentry when it is on.
- **No secrets.** Every string is masked last: URL passwords (`postgresql://user:***@host`), `password=`, bearer tokens, JWTs, known keys and sealed boxes (`zm_api.secrets.scrub`). Provisioning also redacts every sealed value from `last_error` (`runner.redact`).
- **No values from databases, forms, files or the engine (issue 703).** `zm_api.quiet` writes an error that quotes its values as its type, SQLSTATE, constraint and table, or as where in the input it was: never the parameters, Postgres's `DETAIL` or the failing row. Of a refusal by the process engine only its type, status and code are written. Any other error keeps its own text, because that is what finds the fault, and now and then it can quote a value (`invalid literal for int(): '…'`). The traceback, request id, client and route stay, so a fault can still be found. httpx's own line for each call is off, since its address names the file.
- Tests: `apps/api/tests/test_quiet.py`, `test_secrets.py`, `test_sentry.py`, `apps/worker/tests/test_rotate.py`.

**What was written before this** may still hold such values. `HUMAN:` for each environment, once:
1. Railway: look up how long our plan keeps logs and whether old ones can be deleted. If they can't, write down the day they are gone by themselves: test `TBD`, production `TBD`.
2. Sentry, only if `SENTRY_DSN_API` was ever set: look up how long it keeps events, and delete the issues from before this change.
3. Railway log drains or copies someone exported: delete those too.

## Operaton service account (`zm-service`)
Changing `ZM_ADMIN_USER_PASSWORD` alone rotates nothing: Operaton creates the admin user only when it is missing (`CreateAdminUserConfiguration.java:65`). The user changes its own password instead.

```bash
# test first, then production; from inside the worker service, which reaches operaton-<slug>.railway.internal
railway ssh --service worker --environment test
python -m zm_worker rotate-service-account <slug>     # or --all: every ready client
```
What it does, per client (`zm_worker/security.py`). It only takes `ready` clients, a named slug included, and refuses one with a provisioning step running (a re-queued `operaton_service` would deploy the password it read before):
1. Seals a new password as `service_account_password_next` before anything else, so a retry after a crash finishes with it.
2. `PUT /engine-rest/user/zm-service/credentials {password, authenticatedUserPassword: <old>}` as `zm-service` (`UserResourceImpl.java:102-119` checks the old password against the caller).
3. As soon as the engine has it: seals it as `service_account_password`, and for cloud clients sets `ZM_ADMIN_USER_PASSWORD` on `operaton-<slug>` with `skipDeploys` (no redeploy; a rebuilt engine database recreates the user with it). Local clients (`provision-local`) have no Railway service and skip that.
4. Proves it: waits for a 200 with the new password, then checks right away that the old one gets 401. During a login delay every password gets 401, so only a 401 straight after a 200 means anything.

A PUT refused with 401 means nothing changed. On a first run that is final: the sealed password is wrong or `zm-service` is in a login delay, and the command fails at once instead of probing a password the engine never saw (each refused probe lengthens the lockout, for the API too). Only a run that finds a pending password from an earlier run waits up to 150 s for it, because that run's PUT may have gone through.

Seals from different writers (a provisioning step, a rotation) merge into the client's row under a row lock, so neither reverts the other's keys (`runner.open_context`).

**Expect up to about two minutes of failed engine calls** for that client: the API re-reads the registry every 60 s, and each sign-in with the old password meanwhile starts Operaton's login delay (3 s, doubling up to 60 s), during which even the new password is refused. The command waits delays and brief engine outages (5xx) out. Run it at a quiet time. It exits 1 if any client failed; run it again.

Locally the stack's `.env` keeps the old password, so a later `provision-local` of that client fails its sign-in probe until the engine's database is recreated.

## Database connections (TLS)
Every connection to a hosted database is encrypted, and the server's certificate and name are checked (issue 678). Hosted is every host but this machine and a compose service.
- **API, worker, Alembic:** `zm_api/db_tls.py` applies it while connecting, whatever the address says. The sealed addresses and `PLATFORM_DATABASE_URL` stay as they are, and nothing turns it off.
- **Engines:** `DB_URL` has `sslmode=verify-full`, and the certificate is in `DB_CA_CERT`. New clients get both from provisioning. For an engine that runs already: `python -m zm_worker engine-tls <slug>` from inside the worker service (`--all`: every ready or paused client, one after another, stopping at the first failure). It restarts the engine.
- **The authority** is Supabase's own: `zm_api/certs/supabase-prod-ca.pem` holds the certificate of 2021, then the one of 2025, both public, from Supabase's CLI repository. SHA-256 fingerprints: `80:70:25:AD:50:D4:ED:21:9D:2C:9C:7D:29:9C:00:4F:82:4E:B0:0C:F7:F6:5A:FE:F6:07:D0:7B:72:E6:CA:FA` (until 2031-04-26) and `5F:9B:77:95:1A:7A:A1:30:3F:9B:58:EE:A9:BF:A8:9E:35:8C:FD:C1:5F:97:86:FF:10:D4:93:0A:72:2C:9A:E2` (until 2035-09-01). The API and the worker trust both; **an engine trusts the first one only**.
- **To replace it:** change the file (the one the poolers use now goes first), deploy, then run `engine-tls --all`.
- **HUMAN, before the first deploy with it:** compare the file with the certificate in the Supabase dashboard (project → Database Settings → SSL Configuration), then connect to each pooler host with it, on test and then on production:
  ```bash
  psql "postgresql://<user>.<ref>@<pooler host>:5432/postgres?sslmode=verify-full&sslrootcert=apps/api/src/zm_api/certs/supabase-prod-ca.pem"
  ```
  Do the same with a file holding the first certificate alone, which is what an engine has. The API's pre-deploy connects first, so a wrong file stops its deploy; **the worker has no such step and would lose its databases.**

## Data API exposure check
Provisioning turns each client project's Data API off and probes it once (`data_api_off`). `zm-worker check-exposure` repeats those probes for every **ready cloud client**: the PostgREST config must still expose no schema, and the anon key must read nothing (the root, a table in `app`, one in `operaton`). It reads only the plain `supabase_ref` column and the Management API, so it needs no sealing key. It reads the anon key without `reveal=true` (only if that answer masks it does it ask again with it), so no secret key's value passes through it. On a failure it logs the client, marks that client's `data_api_off` step `failed` with the click path (the owner console shows it), and exits 1. A check that can't run (Management API down) also exits 1, but marks nothing.

`--quiet` logs only the counts ("exposure check: 1 of 3 client(s) failed"), no slug, project ref or URL, and turns off httpx's request log lines. A database error is shown by its type only. The GitHub workflow uses it because this fork is **public**, so anyone can read its Actions logs. The details stay in each failed client's `data_api_off` step. Run it without `--quiet` (on Railway, or locally) to see them.

**Fix an exposed client:** Supabase Dashboard → the client's project → Integrations → Data API → off. Then **Retry** in the owner console: it re-runs `data_api_off` (switch off, probe). The client stays `ready` throughout.

### Where it runs
- **Test, daily and on demand:** `.github/workflows/zm-exposure-check.yml` (03:17 UTC; Actions → Z-Matrix exposure check → Run workflow), with `--quiet`. It skips with a notice until its secrets exist. HUMAN setup:
  1. On the test control plane (`zm-platform-test`, SQL editor), a role that can read three columns and mark a step, and nothing else:
     ```sql
     create role zm_exposure_check login password '<generate>';
     grant usage on schema platform to zm_exposure_check;
     grant select (id, slug, status, supabase_ref) on platform.clients to zm_exposure_check;
     grant select (client_id, step), update (status, last_error, updated_at)
       on platform.provisioning_steps to zm_exposure_check;
     ```
     If row level security is on for those tables, add a `select`/`update` policy for the role too.
  2. GitHub → Settings → Environments → `zm-test` (created by the first run, or New environment) → Deployment branches: Selected → `main` → Environment secrets:
     - `PLATFORM_DATABASE_URL` = `postgresql://zm_exposure_check.<test platform ref>:<password>@<session pooler host>:5432/postgres`
     - `SUPABASE_ACCESS_TOKEN` = a Management API token. Supabase has no project-scoped token, so this one reaches the whole org, production included (D16). Prefer a token of a separate org member with the narrowest role that can still read API keys and the PostgREST config (UNVERIFIED which role that is). It doesn't need "API Key Secrets: Read" unless the plain key list masks the anon key. If that isn't acceptable, leave the secret unset and the job stays a no-op.
- **Production, daily: HUMAN, not done yet.** A Railway cron service from the worker image, with the worker's variables:
  Railway → zm-platform → production → New → GitHub Repo → this repo, branch `release`, root `platform`, Dockerfile `apps/worker/Dockerfile` → Settings → Deploy → Custom Start Command `python -m zm_worker check-exposure` (no `--quiet`: Railway's logs are private), Cron Schedule `17 3 * * *` → Variables: reference the worker's `PLATFORM_DATABASE_URL` and `SUPABASE_ACCESS_TOKEN`. Then move it into `.railway/railway.ts` once its cron setting is confirmed there. A failed run shows as a failed deployment in Railway and as `data_api_off` failed in the console.
- **On demand, anywhere with the two variables:** `uv run zm-worker check-exposure`.

## Sealing key (`SECRETS_ENCRYPTION_KEY`)
`zm_api.secrets` seals with `SECRETS_ENCRYPTION_KEY` and opens with it or `SECRETS_ENCRYPTION_KEY_PREVIOUS` (`MultiFernet`). Four steps, so that no service ever meets a row it can't open, even while api and worker deploy at different moments:
1. Generate a key (`uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`), store it in the password manager. On **api and worker**, set `SECRETS_ENCRYPTION_KEY_PREVIOUS` = the **new** key. Deploy both. (Everything still seals with the old key; both keys open.)
2. On both: `SECRETS_ENCRYPTION_KEY` = new, `SECRETS_ENCRYPTION_KEY_PREVIOUS` = old. Deploy both.
3. `railway ssh --service worker` → `python -m zm_worker reseal`: every registry row re-encrypted with the new key in one transaction. It exits 1 and names any row neither key opens; don't go on until it exits 0.
4. On both: delete `SECRETS_ENCRYPTION_KEY_PREVIOUS`. Deploy. Keep the old key in the password manager until production has run a week on the new one.

## Sign-in limits
| What | Limit | Past it |
|---|---|---|
| Sign-ins and accepted invites from one address | 60 a minute | 429 until the minute has passed |
| Sign-ins to one account, client user or owner, right or wrong | 10 in 15 minutes | 429 until the oldest is 15 minutes old; an owner gets one mail about it (#727) |
| Codes of one owner's second step, wherever asked for (#727) | 10 in 15 minutes | 429 until the oldest is 15 minutes old |
| Password mails to one owner | 3 an hour | the same answer, and no mail |
| The same, from a browser that signed in to the account before | its own 10 in 15 minutes | the same |
| Refreshes and sign-outs from one address | 300 a minute | 429; a sign-out still clears the browser's cookie |
| Webhook deliveries from one address, to any client | 600 a minute | 429 until the minute has passed |
| Passwords being checked at once | 2, with 40 waiting | 503, try again in 5 seconds |

- **No lockout:** nothing needs clearing, and open sessions go on. Someone on a new browser may have to wait up to 15 minutes while their account's limit is used up; a browser they used before doesn't.
- An account that doesn't exist is counted and answered the same way.
- The limits are in the API's memory (one replica), so a restart clears them. Constants: `zm_api/auth.py`.
- The address is Railway's `X-Real-IP` (`zm_api/visitor.py`). HUMAN: after the deploy to test, check before promoting that two networks have separate limits, and that a request which brings its own `X-Real-IP` still counts under the address Railway sees: the limits are only as good as that.

## Copies: every client's files and database, outside Supabase (#701)
Supabase backs up the database, not the uploaded files, and deletes a project's backups with the project. So each night the worker (`zm_worker/copies`) copies to one private S3 bucket per environment:

| What | Where | Kept |
|---|---|---|
| each client's uploaded files, checked against their sha256 | `files/<id>/` | while the file has a record; then 30 days as an older version |
| each client's whole database (`app`, `operaton`), of one moment | `databases/<id>/<day>.dump` and its row counts, `.json` | 30 days |
| the codes of cases deleted for good | `deleted-cases/<id>/<day>` | 30 days |
| our own database (clients, owners, sealed secrets) | `databases/platform/<day>.dump` | 30 days |

Dumps and the list of codes are encrypted before they leave the worker, with a public key. **The private key is only in the password manager.** Keep `SECRETS_ENCRYPTION_KEY` there as well, or a restored client list can't be opened.

- **The brake:** when more than 5% of a client's copied files, and more than 20, lost their record in a night, nothing is deleted from the copy and every owner gets a mail.
- **A bad copy** is named in the console above the clients, and mailed after two days. It is tried again every hour.
- **A case deleted for good** stays in older dumps and as an older version of its files for up to 30 days.

### Set it up: HUMAN, once for test and once for production
The permission names below are from AWS's documentation and haven't been tried on an account.
1. Create a bucket in the clients' region: all public access blocked, versioning on, default encryption on.
2. Lifecycle rules for the whole bucket: remove noncurrent versions after 30 days, and give up unfinished uploads after 2. For each of the prefixes `databases/` and `deleted-cases/`: expire current objects after 30 days, and remove their noncurrent versions after 1.
3. A user of its own for the worker, with this policy and nothing else. It has no `s3:DeleteObjectVersion`, so a stolen key can't remove a copy for good:
   ```json
   {"Version": "2012-10-17", "Statement": [
     {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:ListBucketVersions"], "Resource": "arn:aws:s3:::<bucket>"},
     {"Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::<bucket>/*"}]}
   ```
4. On your own computer: `zm-worker copy-key --out private.pem`. Put the file's text in the password manager, then delete the file.
5. Railway → worker: `BACKUP_BUCKET`, `BACKUP_REGION`, `BACKUP_ACCESS_KEY_ID`, `BACKUP_SECRET_ACCESS_KEY`, `BACKUP_PUBLIC_KEY` (what `copy-key` printed). With some of them missing, none are made and the log says which.

### Bring something back
- **Files missing from Storage:** `zm-worker restore-files <slug> --check` lists them, without `--check` it puts them back. One that had left the copy comes from its older version, for 30 days.
- **A database restored in Supabase to an earlier moment:** the worker sees it within a minute and stops the daily cleanup for that client, since every file uploaded after that moment has no record any more. Bring back what is missing, delete again the cases that came back (`open-copy <slug> --deleted-cases`, with the last day before the restore, lists those deleted for good), then press **Everything is back: allow the cleanup** above the clients.
- **A dump:** `zm-worker open-copy <slug> --day YYYY-MM-DD --private-key private.pem --out client.dump` (`--platform` for ours, `--id` for a client that is gone).

### A client on a restored project: HUMAN
For a database that has to go back to an earlier moment, or a project that is gone. The client is closed from step 1 to step 7.
1. **Pause the client** in the console, and wait until every case is held.
2. **Restore.** Choose one:
   - *In place:* Dashboard → project → Database → Backups → Point in time. The reference stays the same.
   - *Into a new project,* when Supabase offers it. Its name must start with our prefix (`zm-`).
   - *From our own dump,* when the project or its backups are gone: create an empty project in the same region, with a name that starts with our prefix. On your own computer run `open-copy`, then `zm-worker load-copy client.dump --dsn <the new project's session pooler address, as postgres>`. Delete the opened dump.
3. **On the worker** (`railway ssh`): `zm-worker restore-client <slug> --ref <the project's reference>`. It sets new database passwords, turns the Data API off, makes the bucket, starts the engine on the restored database and proves that it answers, and only then changes the client list. Last it puts the files back from the copy.
   - If it stops, the client stays closed on its old project and the console shows it as Suspended. Solve what it says and run it again. With the old project's reference it goes back to that one.
4. If it says **ATTENTION**, don't resume: the engine's tables and ours are of two moments. Use another restore point or dump.
5. **Look at what the restored moment doesn't know:**
   - people who left or changed roles since: take their access away again;
   - cases deleted for good since: delete them again. `open-copy <slug> --deleted-cases` with the last day before the restore lists them;
   - what people did since then is lost. Tell the client from which moment they go on.
6. **Resume** in the console. Then, above the clients, allow the cleanup once nothing is missing.
7. **Connector calls** that were open at that moment stand as stopped steps. For each, look in the other system whether it arrived, then try it again or settle it.
8. Delete the old project by hand once the client has worked on the new one for a week. Its backups go with it.

What isn't sent again: mail that waited at that moment, and invites. What can be: a reminder or an overdue mail, when its deadline passed between the restored moment and the pause and the case is still open. Everybody signs in again.

### Monthly check: HUMAN
Open one dump, then `zm-worker check-copy client.dump --counts client.json --dsn <an empty database of the same Postgres version>`. It restores the dump and compares the rows. Delete the database and both files afterwards.

## Backups and point-in-time recovery: HUMAN
1. **Enable PITR** on each client project, and on `zm-platform`: Supabase Dashboard → project → Database → Backups → Point in time (a billed add-on; it may need a larger compute size first). Record the retention chosen.
2. **Drill:** restore one client project to a point in time into a **scratch project** (Database → Backups → restore to a new project), never over the live one. Check rows in `app.releases`, `app.cases`, `app.submissions` and `operaton.act_ru_task` against the source at that time. Delete the scratch project afterwards.
3. Record the result here:

| | Value |
|---|---|
| Date, by | TBD |
| Project | TBD |
| Restore point (timestamp) | TBD |
| Rows checked (table: count, matches?) | TBD |
| Time taken (start → scratch project usable) = RTO | TBD |
| Data loss window = RPO | TBD |
| Notes | TBD |

## Still open (HUMAN, #58)
- Run `rotate-service-account` on test, then production.
- The exposure check's secrets on GitHub, and the production Railway cron.
- PITR on every project, and the restore drill above.
