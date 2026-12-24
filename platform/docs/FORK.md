# Our fork of Operaton — deltas, CI, upstream sync

`Adityashandilya555/retail_expansion_platform` is a fork of `operaton/operaton`. Operaton is the base project; Z-Matrix lives in `platform/`. Every change outside `platform/` is listed here so upstream merges stay predictable.

## Fork deltas (outside `platform/`)
| File | Change | Why |
|---|---|---|
| `.github/workflows/build.yml` | `paths-ignore` += `platform/**`, `.mcp.json`; Sonar job gated on `vars.SONAR_ENABLED == 'true'` | Platform-only commits shouldn't trigger the 15–20 min Operaton build; no SonarCloud project on the fork |
| `.github/workflows/pr-build.yml` | same as above | same |
| `.github/workflows/migration-test.yml` | `paths` += `!platform/**` | Our Supabase migrations aren't Operaton's schema; without this every platform migration PR would run the 5-database rolling-update matrix (S1-01) |
| `.github/workflows/zm-exposure-check.yml` | new | Daily (03:17 UTC) and on-demand `zm-worker check-exposure` against the test environment (#58): every ready test client's Supabase Data API must stay off. Secrets `PLATFORM_DATABASE_URL` and `SUPABASE_ACCESS_TOKEN` in the GitHub environment `zm-test` (limited to `main`); skips with a notice until both are set. No uv cache, since the job holds secrets. Setup: `platform/docs/SECURITY.md` |
| `.github/workflows/zm-agent-eval.yml` | new | Agent eval (S2-17, #48), paid, so only when a person starts it: when the `agent-eval` label is added to a PR (one run; remove and re-add the label to run again) or by manual dispatch (any branch, input `max_cost`, default 25 USD). Never on pushes or merges. `zm-agent-eval --driver dock` runs every case in `platform/apps/api/tests/agent_eval/cases` through the dock's real agent loop against pilot-local on a local stack (Supabase CLI vault, `pg-platform`, `operaton-pilot`, registered as `scripts/e2e.sh` does), and writes the pass rate, token cost and each case's result to the job summary (report also uploaded as `agent-eval-report`). Fails below 90% or when a case in `tests/agent_eval/baseline.json` fails twice in a row. Capped per run with `--max-cost` (from the `max_cost` input via env) and `--deadline-min 95` (under the 120-minute job timeout); cases left are reported as not run, and the report is rewritten after each case. Needs the repository Actions secret `ANTHROPIC_API_KEY` (each run calls the API); until it is set, and on PRs from forks, it fails and says nothing was evaluated. No uv cache, since the job holds a secret |
| `.github/workflows/zm-agent-eval-reminder.yml` | new | Free reminder for the agent eval (#48): on PRs touching the agent, its MCP surface, the draft store, `tests/agent_eval/**`, the workflow schema, the templates or block manifests, lists those files in a notice and the job summary so a reviewer can decide on a paid run. No secrets, `contents: read`, never fails, never runs the eval |
| `.github/workflows/zm-operaton-image.yml` | new | Builds `platform/infra/operaton` (official 2.2.2 + our `default.yml` and `upgrade.sql`, no engine code change, #67) for amd64 + arm64 on pushes to `main` touching it, and pushes `ghcr.io/adityashandilya555/zm-operaton:2.2.2-zm.<run>` + `sha-<short>` with `GITHUB_TOKEN` (`packages: write`). The package is public so Railway pulls without credentials (S1-02) |
| `.github/workflows/zm-web-deploy.yml` | new | Deploys `zm-web` and `zm-console` to Vercel, only when a person runs it (inputs `app`, `target`) or adds the `deploy-preview` label to a PR (one preview); production needs `main` and that commit's platform CI green; a fork's PR can't deploy |
| `.github/workflows/zm-platform.yml` | new | Z-Matrix CI (runs on PRs, including `main` → `release` promotions, and on pushes to `main`, one run per commit there, never cancelled by the next, since Railway waits for it (#560); not on pushes to `release`, which only receives already-checked promotion PRs, D16): `python` (uv workspace: ruff, pytest on every core of the runner with pytest-xdist + coverage on the `sysmon` core), `web` (pnpm workspace: tsc, eslint, vitest + coverage, client-app build check: no `/dev/ui`, no Google Fonts, initial JS ≤ 310 kB and all JS ≤ 600 kB gzip; Impeccable detector from the lockfile (`platform/package.json`), advisory: findings as PR warnings and in the run summary, the `impeccable` artifact uploaded even after an earlier failure, the job failing only when a scan fails, #32), `design-qa` (#59: Playwright's design QA of the dev previews in four parallel shards, `design-qa-n` artifacts; on a PR only when the guard's `ui` output says the client app's UI can have changed), `zm-integration` (Supabase CLI db, plus Storage behind Kong and Auth (whose running makes `supabase status` print the stack's own service key) for the files tests, #51, + client vault migrations via `zm-worker vault-migrate`, S1-03b + `docker compose up --wait` + `pytest -m integration` with coverage, S1-01; in three shards, each on its own stack, split by whole test file and CI time by `platform/conftest.py` from `platform/tests/shard-seconds.json`); `zm-isolation` (#31: `zm-compat --fixtures`, then the two local clients with their own credentials + `pytest -m isolation` with coverage; not a required check, as no check is: see the ruleset row); `zm-e2e` (#57: the two local clients and both engines as `zm-isolation` sets them up, `scripts/e2e.sh` seeds the e2e users and runs Playwright's per-role suite in Chromium, whose download is cached by `platform/e2e/package.json`; the `playwright-report` artifact is uploaded on failure); freshness checks that the committed `workflow.schema.json` and `packages/schema/ts` match the Pydantic models (S1-07), and that `packages/api-client` (`openapi.json`, generated `src/schema.d.ts`) matches the API (S1-05) + SonarQube Cloud scan reading the `coverage-*` artifacts of `platform/` (project `Adityashandilya555_retail_expansion_platform`, secret `SONAR_TOKEN`), only for `platform/**`. Operaton's own Sonar jobs in `build.yml`/`pr-build.yml` stay off (`SONAR_ENABLED` unset) until the first `area:engine` change |
| `.github/ISSUE_TEMPLATE/zm_spec.yml` | new | spec-driven issue template |
| `CLAUDE.md`, `.mcp.json`, `.claude/commands/*`, `.claude/agents/*` | new | agent setup (upstream `.claude/skills` untouched): MCP servers supabase, vercel, railway, sourcegraph, rea; commands `/refine-issue`, `/implement-issue`, `/infra-check`; subagent `operaton-researcher` |
| `.claude/settings.json` | new | declares the Impeccable plugin marketplace pinned to a release tag (`extraKnownMarketplaces`, #32); no permissions, hooks or env |
| Repo settings: ruleset `main` | require a PR (0 approvals), block force pushes and deletion, no bypass; **no required status checks**. Source: `platform/infra/github/ruleset-main.json`, applied with `gh api -X POST repos/Adityashandilya555/retail_expansion_platform/rulesets --input platform/infra/github/ruleset-main.json` (to change it: `-X PUT .../rulesets/<id>`) | Adi merges his own PRs once CI is green; collaborators' PRs get his review. CI is path-filtered (`zm-platform` only on `platform/**`, Operaton builds skip `platform/**`), so a required check would never report on the other kind of PR and would block it forever (S1-01) |
| Repo settings: ruleset `release` | on `refs/heads/release`: require a PR with **1 approving review** (not the author's; stale approvals kept, since the PR's head is `main`), merge commits only, block force pushes and deletion, no bypass, so every promotion needs a second collaborator, no required status checks. Source: `platform/infra/github/ruleset-release.json`, applied with `gh api -X POST repos/Adityashandilya555/retail_expansion_platform/rulesets --input platform/infra/github/ruleset-release.json` | `release` is what production deploys (D16, #61). It moves only by a reviewed `main` → `release` promotion PR (merge commit), after the change has been checked on test. Steps: `platform/docs/ENVIRONMENTS.md` |
| Engine modules | none yet | each future engine change gets a row here + an `area:engine` issue |

## Operaton workflows on the fork
**Kept — build and test the base project:**
| Workflow | Runs on | What it guarantees |
|---|---|---|
| `pr-build.yml` | PRs to `main` touching Operaton | Maven build + unit tests; integration, Spring Boot starter, Quarkus and webapps-neo tests when relevant |
| `build.yml` | push to `main` | full build + tests, uploads Operaton Run/Tomcat distro artifacts (used for our engine image when we change the engine) |
| `migration-test.yml` | PRs touching `**/*.sql` outside `platform/`, weekly, manual | DB rolling-update/migration safety (we run Operaton on Postgres/Supabase). GitHub had it as `disabled_fork`; enabled in S1-01 |
| `unit-tests-with-databases.yaml` | manual | engine tests against **PostgreSQL** etc. on this fork's source — run before shipping an image built from the fork; an unmodified official release is pinned on the evidence in `platform/AGENTS.md` → CI instead (#67) |
| `zizmor-check.yml` | workflow changes | security lint of all workflows incl. ours |
| `lint.yml` | PRs touching ADR markdown | markdown lint (non-blocking) |
| `experimental.yml`, `maintenance.yml` | manual only | harmless; available if needed |

**Disabled on the fork** (upstream project maintenance, need upstream-only secrets, or harmful here):
`sync-labels.yml` (deletes every label not in Operaton's list — would wipe ours), `label-pr.yml` (adds upstream labels), `stale.yml`, `auto-merge.yml`, `check-for-new-contributor.yml`, `good-first-issue.yml`, `update-changelog-noteworthy.yml`, `update-dependabot-milestone.yml`, `update-nodejs.yml`, `update-sbom.yml`, `code-cleanup.yml`, `reports-and-docs.yml`, `slack-link-check.yml`, `nightly-trigger.yml` (costs minutes; run `pr-build`/`integration-build` manually instead), `release.yml` and `integration-build.yml` (publish to Maven Central/Docker with Operaton's GPG/OSSRH secrets).
`scripts/setup-fork.sh` in the Retailexpansion workspace applies this list; re-enable any with `gh workflow enable <file> --repo Adityashandilya555/retail_expansion_platform`.

Optional: create a free SonarCloud project for the fork, add secret `SONAR_TOKEN`, update `sonar.organization` in a fork delta, then set repo variable `SONAR_ENABLED=true`.

## Syncing upstream
The fork tracks **the upstream release tag production runs** (`platform/infra/operaton/Dockerfile`), not `upstream/main` and not the head of a release branch. When production moves to a new patch (#67), merge that tag in the same change, so the source always equals the engine we run:
```bash
git fetch upstream --tags
git rev-parse vX.Y.Z^{commit}    # check it is the commit of upstream's vX.Y.Z release
git switch -c chore/sync-upstream-vX.Y.Z origin/main
git merge --no-ff vX.Y.Z         # never rebase or squash: the upstream history must stay
# resolve conflicts using the delta table above, then check that only the fork deltas remain:
git diff --name-status vX.Y.Z HEAD -- . ':!platform'
gh pr create --repo Adityashandilya555/retail_expansion_platform --base main
```
Merge the PR with a **merge commit**, never squash or rebase, or the next tag will not merge cleanly. `upstream/main` (the next minor line) is merged only when we move production to that minor line.
After a sync, re-check that the disabled workflows are still disabled. New upstream workflows arrive enabled. A merge that rewrites a disabled workflow's file can also turn it back on: the `v2.2.2` merge (#369) re-enabled `update-nodejs.yml`, `code-cleanup.yml`, `reports-and-docs.yml` and `slack-link-check.yml`, which were disabled again on 2026-12-17. To check, list every workflow that is `active`, and disable each that is in the list above (`gh workflow disable <file> --repo Adityashandilya555/retail_expansion_platform`):

```bash
gh api repos/Adityashandilya555/retail_expansion_platform/actions/workflows --paginate \
  --jq '.workflows[] | select(.state == "active") | .path'
```

**Selective sync (2026-12-16).** The fork branched from upstream `main` at `b14e632370` (2026-10-08), before `v2.2.0`, while production runs the `operaton/operaton:2.2.2` image (`platform/infra/operaton/Dockerfile`). Only these upstream commits were cherry-picked (`-x`, same patch as upstream). The runtime ones are all already in `v2.2.2`, and the last two are test-only, so nothing changes at runtime; the fork's source now matches the engine we run where it matters. The tag merge below took them as already applied.

| Upstream | What | Why us |
|---|---|---|
| `cc9489c2d5` (#3819) | engine regressions in parsing, migration, delegate signalling, queries, modification, external-task retries | we migrate running sites, start cases with instructions, retry connector steps |
| `d24f4ac01d` | security: expressions nested in a task query's or-queries are validated too, so disabled ad-hoc and stored expressions can't slip through | engine task queries |
| `4c37026cd9` | security: task access checked on the singular attachment and comment REST endpoints | the API calls Operaton over REST |
| `a2dd74d031` | security: Cockpit plugin queries honour `disabledPermissions` | webapps (not started with `--rest`) |
| `1f78e49112` | security: first-run setup closes once any administrator exists | webapps (not started with `--rest`) |
| `aa8352060d` (#3859) | security: pins `httpcore5-h2` (CVE-2026-54428; kept on our own `version.httpcore5-h2`, 5.4.4, which the 2.1 patch predates) and `jakarta.mail` 2.0.2 (CVE-2025-7962) | dependency management |
| `c0dec93e13` (#4062) | test-only: Operaton Run's `AbstractRestTest` registers its context's engine before each test. Without it, `CorsConfigurationEnabledWildcardTest` fails with "No process engine available" whenever it runs after `CorsAuthenticationTest`, whose closing context unregisters the shared `default` engine | the engine fixes above rebuild every module, so PR Build runs Operaton Run's tests, and this PR's first build failed on it |
| `17ec868570` (#4072) | test-only: `CompetingHistoryCleanupAcquisitionTest` syncs on its own command's monitor. Its interceptor used a static field set after the cleanup thread starts, so the two threads could wait on different monitors and hang the build (upstream #4067) | it hung this PR's PR Build re-run for over an hour |

Left out on purpose: the other ~380 commits since the branch point (dependency bumps, mostly the webapps' frontends; CI, docs, tests, webapps features) and `07dd508852`, needed only with MyBatis 3.6.0. Engine patch upgrades on `release/2.2.x` since `v2.2.2` (PostgreSQL driver, Netty, MyBatis, Groovy) reach production by moving the image to `2.2.3` once it is released (#67), not by cherry-picks.

**Merge of `v2.2.2` (2026-12-17, #369).** One `--no-ff` merge of the upstream tag `v2.2.2` (`76a6873d18`, "Releasing version 2.2.2") into `main`, bringing in the release-line commits the selective sync above left out. The cherry-picks above match `v2.2.2`'s content and merged as already applied. After it, the tree outside `platform/` equals `v2.2.2` except the fork deltas above, and the root `pom.xml` is `2.2.2`. Two conflicts:
- `.github/workflows/pr-build.yml`, the static-analysis job: took upstream's `needs` (`determine-pr-config`, `build`) and its `needs_static_analysis` condition, and kept our `vars.SONAR_ENABLED == 'true'` gate in front.
- `bom/internal-dependencies/pom.xml`, comment only: the `httpcore5-h2` comment our follow-up (`c4bae41c04`) reworded. Both sides use `version.httpcore5-h2`, so we took upstream's comment and the file equals `v2.2.2`.

## PRs and issues target the fork
GitHub defaults a fork's PRs to the parent. Always `gh repo set-default Adityashandilya555/retail_expansion_platform` and `--repo Adityashandilya555/retail_expansion_platform`; in the web UI check the base repository before clicking "Create pull request".
