# Plan: build a client structurally, rehearse it with sample data, then release

Status: **proposal** (2026-12-16; revised the same day for review comments, the connector study and
CMMN). No code yet. Each part below becomes spec issues once agreed.

Five asks, one plan:

1. **Build** a client's app by a procedure the server checks, starting from the business objects the
   process revolves around, instead of a prompt the agent may or may not follow.
2. **Import** data through a wizard that asks one clear question per step, instead of a grid of
   checkboxes.
3. **Rehearse** every publish in the client's own vault: fake members with test passwords, sample
   sites, a version change and its migration. Then **Release** wipes the rehearsal and the real
   client is invited. No separate environment.
4. **Connectors**: decide what runs them, keep rehearsals from calling real systems, and leave room
   for a catalogue like Flowable's without configuring one now.
5. **Version changes**: see what CMMN would teach about decisions a case already passed when its
   flow changes.

## 1. What happens today (from the code)

### The build procedure is prose

- Everything the agent should cover is a list in the prompt: departments, what a case is called,
  stages, steps, approvals, conditions, deadlines, rejects, notifications
  (`apps/api/src/zm_api/agent/prompts/configure.md:34-48`). So are the page recipes, "The list page
  (e.g. Sites)" among them (`configure.md:158`).
- `/mcp` sends the same prose as its server instructions (`mcp_endpoint.py:50-55`, everything from
  "Read before you edit."). The console's agent, an outside Claude and `/app/mcp` all depend on
  the model reading it and following it.
- Nothing checks that it was followed. Validation checks that what exists is consistent
  (`packages/schema/src/zm_schema/semantics.py:2171-2262`: page keys, layouts, regions, blocks,
  nav targets). It never asks whether something is missing. The page warnings cover only "a page
  that is a single table with no hero" and "a stage with no short name" (`semantics.py:2470-2503`).
- Nothing requires a flow to have its pages. The templates ship them (`blank`, `qsr`,
  `matrix-retail`: home, a list page with `case_table`, a case page, nav), but `add_flow` and
  `import_fragment` add none. The prompt mentions the case page in one sentence (`configure.md:81`)
  and the list page only as a recipe. The eval for a new flow
  (`tests/agent_eval/cases/31-add-vendor-flow.yaml`) checks the flow, its starter, its case code
  and `valid: true`, and nothing about pages. **That is how the recent client went out without its
  Sites page:** every check passed.

### Test data and versions are only ever tried on the real client

- The preview studio's data is believable but mock (`preview_mock.dataset`, `preview_mock.py:741`).
  It covers cases at every stage, people per department and level, and values per field type, but
  nobody can sign in to it.
- The sandbox engine (`sandbox.py`, #226) deploys a draft, walks a scripted case
  (`simulate_case`) and deletes it again. It proves the BPMN, not the app.
- Fake people can be made: `users.seed_users` (`users.py:163`) creates active users with passwords
  and memberships and mirrors them into Operaton. Only `scripts/e2e_users.py` and
  `matrix-retail/demo-users.json` use it, and the console has no way in.
- Version changes have real machinery. Release vN is immutable (`publish.py`), and running sites
  can be moved: impact, move, auto-move (#333) and skipped steps (`migration.py`). The only place
  to see it work is a client's real cases.

### Import is one screen of choices

- `apps/web/src/Import.tsx:106-195` puts everything on one screen: columns, ID, status, the status
  map and the stage dates.
- The status map is a `Checkbox.Group` per distinct status value (`Import.tsx:161`). Each one
  offers every stage, plus Completed, plus "Closed in" every stage: **2n+1 checkboxes per value**,
  21 for a 10-stage flow. #345 made a new tick move the old one; the grid stayed.
- A select cell that doesn't match an option exactly refuses its row ("'Bengaluru' isn't an
  option of City", `imports.py:275-294`), and there is no step to map sheet values to options.
- Columns are matched by name similarity ≥ 0.75 (`imports.py:254`). Required fields left without
  a column only show up as per-row errors in the dry run. There is no sheet to download that
  already matches the flow.

## 2. Part A: the build procedure, object first, checked by code

The idea: what the agent must cover becomes **data in the draft** plus **a function that says what
is missing**. Every surface (dock, `/mcp`, `/app/mcp`) reads the same answer from a tool. The
prompt keeps only *how* to model things, not *what* to remember.

### A1. The brief is data (`workflow.json` `brief`, schema v6)

A `brief` section, written by `set_brief` and read by `get_brief`. Like every edit it goes through
`drafts.apply_change`, so it gets the change log, undo, `draft_sha256` and `diff_vs_live` for free.
The compiler ignores it.

| Brief part | Holds | Becomes |
|---|---|---|
| **objects** | each thing the process revolves around (Site, Vendor, Purchase order): label, case code, the field that names one, list columns, who starts one, objects it links to (lookup, `start_case`), whether old records will be imported | one flow each, its list page and case page |
| **actors** | departments and levels, roles, regions, reporting managers | `org` |
| **lifecycle** | per object: stages, their order, what runs at the same time | stages, `after`, lanes (`add_parallel`) |
| **steps** | per stage: who does it, what they fill in, documents, buttons | tasks, forms, fields, document slots, outcomes |
| **approvals** | who approves what, from which amount, N-of-M | `set_approval_chain` |
| **conditions** | what only some cases need, what data decides | `set_skip_if`, `add_decision`, `set_routes`, `run_if`, rule tables, `add_watch` |
| **repeats** | work per item of a list | `add_for_each` |
| **time** | deadlines and escalation, waits, recurring and date-driven starts | `set_sla`, `add_wait`, `set_schedule`, `add_date_rule` |
| **automation** | other systems: connector steps, events, one case opening another | `add_step` integration, `add_event`, `start_case` |
| **exits** | reject, withdraw, close, hold, cleanup after a close | `on_reject`, `set_flow_controls`, `set_cleanup` |
| **telling** | business statuses, who is told of what | `set_statuses`, `set_sets_status`, `set_notifications` |
| **views** | home, department pages, KPIs | pages, nav, `add_kpi` |
| **data** | sheet of old records expected; how many sample sites to rehearse with | import (Part B), rehearsal (Part C) |

Since #229 the guided session asks by its own parts, in order: `central_object` (compulsory),
`associated_objects`, `organisation`, `tasks`, `approvals`, `roles`, `deadlines`, `pages`. The names
above still load, each counted under one of these (`zm_schema/session.py`).

Each item carries a state: `open`, `answered` (with the owner's words), `default` (our default,
offered and accepted), `not_needed`, or since #229 `later` (a later release, or not possible yet) and
`example` (a template's own words, not answered yet). The agent's "ask every gap in one message"
(`configure.md:47`) becomes "ask the brief's open items".

### A2. Coverage is a function: `zm_schema.coverage(doc) -> list[Gap]`

It sits next to `page_warnings`. `validate_draft` returns its gaps, and a new read tool,
**`next_steps`**, returns them grouped by phase (A3). Each gap names the tool that closes it.
First rules (since #539 every rule, its phase and what it stops by default are in `RULES`,
`zm_schema/coverage.py`; `zm_api/checks.py` decides what a gap stops for one client):

| Rule | Severity |
|---|---|
| every flow has a **list page** (`case_table` whose `flow` is it) **and a nav item** to it | **error** (the Sites miss) |
| every flow has a **case page** (`layout: case`, `flow` set) | **error** |
| every flow has a stage and every stage a step (#536: a draft may hold an empty one, nothing that runs may) | **error**, phase 3 |
| a case can come to every step and every approval (`zm_schema/unreached.py`, #751): not one whose buttons all go past it, or whose rule can never hold; one only sent back to counts as reached | **error**, phase 3; a person may pass it |
| no run failed on the draft itself (`path_broken`, #697): the engine failed at a step whose form would have taken what was sent, or refused the draft. Cleared by the same move with the same values, or by a change to the process | stops Release to client, and a live client's Publish; nobody can pass it |
| every path was taken by a run (`paths_proved`): each release's own take a reason, and the check can't be set to only warn (#697) | the same, and a person may pass it |
| every brief item is `answered`, `default` or `not_needed` | error before Publish |
| no step replaces another's answer unseen: open at once, items of a for-each, or after a rule went by it (`zm_schema/overwrite.py`, #644) | stops Release to client, and a live client's Publish, where nobody is asked and a rule reads it; else a warning |
| every department that owns a stage has its department page and nav item (recipe `configure.md:160`) | warning |
| a home page with a hero; every KPI shown by some tile | warning |
| every flow has business statuses, and something sets them | warning |
| every lookup's source and every `options_from` list exists | error (#539) |
| every connector step's connection is set in the console (nobody can pass it, #697), and its last test worked (`connections.py`, #533) | stops Release to client (a rehearsal never calls out, C2), and a live client's Publish (#539) |
| every event's secret is set in the console (`hooks.py`) | stops Release to client, never a Publish (#542) |
| a release is published and the draft has nothing left to publish; one full case was run to its end on it (`ready.py`) | stops Release to client, never a Publish (#542) |
| every level and role a step needs has a real person (`ready.py`) | warns at Release to client: real people are invited only after it (#542) |
| every path was proved (A4) | stops Release to client, and a live client's Publish (#539) |

The two page rules can be errors at once, because all three templates already pass them.

### A3. Phases: the server says where the build is

`next_steps` works out the phase from the brief and the coverage. Nothing here is a mode the
model keeps in its head:

1. **Brief**: objects and actors
2. **Lifecycle**: flows, stages, lanes
3. **Steps and forms**: tasks, fields, documents, approvals
4. **Rules**: decisions, skips, routes, `run_if`, rule tables, watches, for-each
5. **Time and automation**: SLAs, waits, schedules, date rules, events, connectors, `start_case`,
   sub-flows
6. **Views**: object pages, department pages, home, KPIs, nav, statuses, notifications
7. **Proof**: `validate_draft`, `check_publish`, a simulation of every path (A4)
8. **Rehearse** (Part C)
9. **Release** (Part C)

Edits may come in any order, as the owner talks. Publish needs phases 1-7 clear of errors. The
prompt's method shrinks to "call `next_steps`, close its gaps, call it again". The modelling
rules stay, because they are about how to model, not what to remember. `/mcp` and `/app/mcp` get
the same behaviour with no prompt changes, since it is a tool. MCP `prompts` (`build_client`,
`change_flow`) start by calling it.

### A4. Proof is a record, not a claim

Today "simulate each branch and each reject" (`configure.md:68-70`) is something the agent says it
did. Instead, every `simulate_case` and `test_rule_table` run is recorded against the process it
ran on (client table `app.draft_checks`): `zm_schema.process.digest`, a fingerprint of the draft
without what people only read (names, labels, help texts, icons, pages, KPIs, the brief; issue 735).
So renaming a KPI keeps every proof, and changing an approval, a required field or a deadline undoes
them. Coverage then lists the paths no recorded run took on the current process:

- the normal path;
- each decision branch;
- each route of a step and "otherwise", and each button that jumps (`to` a step or `@close`);
- each skip rule and each stage's `run_if`, both ways (the step skipped and done, the stage run and
  skipped);
- each reject outcome, and each send-back by the step it goes to;
- each step trigger (a stage waiting for one step of another): started while that step's stage was
  still open, and "not met", started because that stage ended without the step;
- each lane;
- each wait or timer (`advance`);
- each connector step done, and `refused` too when the step has `on_error` (`simulate_case` accepts
  `refused` only then, `sandbox.py:327-330`). A step without `on_error` fails into Attention, which
  the rehearsal shows (C2);
- each approval threshold, just below and just above.

Only ways a case can take are listed (`zm_schema.reach`), or a draft could never be finished: a
branch whose condition can't hold where it stands, a route behind one that always wins, a trigger on
its stage's last step ("still open" can't happen), a step after a button that always closes the case.
What can't be decided stays listed.

`next_steps` writes the missing scripts' skeletons.

### A5. Recipes become tools

The page recipes in `configure.md:145-172` move into code:

- `add_object_views(flow)` makes the list page (`case_table` with the Active, Awaiting me,
  Completed and Closed tabs; cards for 8 stages or fewer), the case page (`case_header`,
  `case_fields`, `case_tasks`, and `case_comments` in the Activity tab) and the nav item.
- `add_flow` and `import_fragment` call it, so a new flow can't arrive without its pages.
- `add_department_page(department)` does the same for a department page.

### A6. Evals

- `31-add-vendor-flow` and the brief cases `52`-`54` expect a list page, a case page and a nav
  item for each flow.
- New cases: a scheduled flow, a connector with a refusal, parallel lanes with a join, a date
  rule.
- A procedure case: the agent calls `next_steps` until no error is left, and asks the brief's open
  items in one message.

## 3. Part B: import, step by step

A Mantine `Stepper` in the client app's Import (`Import.tsx`), with the same wizard in the console
for a rehearsal client (Part C). One question per step:

| Step | Asks | Instead of |
|---|---|---|
| 1. What and file | which object (flow), people or a data list; the sheet. **"Download a sheet for Sites"**: the flow's fields as headers, with ID, Status and the stage dates, and a drop-down per select (openpyxl, which the API already uses to read) | guessing the headers |
| 2. Columns | one row **per field**, required fields first: the column it comes from, three sample values, and how sure the match is (`sheets.similarity`; the agent's `propose_import_mapping` as a suggestion). Columns left over are listed as "not imported". A required field with no column blocks Next. | one row per column; a missing required field found per row in the dry run |
| 3. Values (new) | for each select, lookup, department or level column, each distinct sheet value against the options, matched by similarity; an unmatched one gets "→ option" or "leave empty" | a row refused for "Bengaluru" vs "Bangalore" |
| 4. Statuses | one row per distinct status value, **with its count of rows**, and one choice "where is a site with this status": *In stage…* / *Completed* / *Closed in stage…*. "In several stages" opens a multi-select of only the stages that can run together (`imports._after`). | 2n+1 checkboxes per value |
| 5. Dates | per stage, the column with its end date (optional) | same, kept |
| 6. Dry run | problems **grouped by kind with counts**, then rows; download the sheet back with a "Problem" column. Writes nothing. | a flat per-row list |
| 7. Import | batches with progress; undo while nothing was done on the sites since (unchanged) | same, kept |

API changes:
- `ImportMapping` gains `values: {field: {sheet_value: option_id}}`, which `_value` reads first.
- New: `GET /app/admin/imports/template?flow=` returns the sheet.
- The dry run returns grouped problems.

The import engine itself (`start_imported`, stage tokens, undo) does not change.

## 4. Part C: rehearse in the client's own vault, then release

### Where the rehearsal lives

**Decision:** before a client goes live, the rehearsal runs **in that client's own vault**: its
Supabase project and its Operaton. Until its admin is invited, the vault holds no real data, so
nothing new has to be provisioned. The alternatives cost more:

- **A vault per rehearsal** means another Supabase project and another Railway Operaton per client
  (`clients.py` provisioning). That is the separate environment we want to avoid.
- **Test data beside a live client's real data** means scoping about 450 `app.<table>` references in
  37 API modules, plus Operaton tenants, which nothing uses today (`operaton.py` only reads
  `tenantId`). A missed filter would show fake data to real people.

### C1. A client is in rehearsal until it is released

- `platform.clients` gains `stage`: `rehearsal` then `live`, beside the existing `status`
  (provisioning, ready, revoked).
- New clients start in rehearsal. The console shows a Rehearsal banner and a Rehearsal tab.
- **Everyone who joins a rehearsal is a rehearsal user.** Refusing `invite_client_admin`
  (`people.py:417`) alone isn't enough: the test admin could still invite someone through
  `people.invite` (`people.py:355`), the one path behind inviting a person and the people importer
  (`imports.py:775`), and the link it returns works with `POST /auth/invite/accept`
  (`auth.py:464`). So in rehearsal `people.invite` creates a rehearsal user with the test
  password and returns no link, and accepting an invite is refused. A link shared by hand can't
  bring a real person in.

### C2. Publish, then rehearse

Publish works as it does now: release vN on the client's Operaton. In rehearsal the Publish dialog
then offers the **rehearsal cast**:

- **Test client admin and members.** By default one person per persona from the preview's persona
  list (`GET /owner/clients/{id}/preview/personas`, `preview.py:489`): each department and level,
  each role holder, each region approver, managers set. They are created with `users.seed_users`
  and flagged `app.users.rehearsal`. The owner can add more fake members (name, department,
  level, role, region, manager). Making the cast again adds who is missing and retires (deactivates)
  the ones it made that the draft no longer needs, never a member the owner added
  (`app.users.cast_as`, issue 529). Every member shares **one test password**, shown in the console
  (sealed; "new password" replaces it).
- **Sign in as.** Each member has an "Open the app as" button that signs the owner in to the client
  app as that member. This only works for rehearsal users.
- **Sample sites.** "Add 20 sample sites": `preview_mock.dataset` makes the values and the
  positions, and `imports.start_imported` places them. That is the same path a real import takes,
  so the import gets rehearsed too. The sites land in the right stages with tasks in the right
  inboxes. Data lists get sample rows. Alternatively, "Import a sheet" (Part B).
- **Nothing leaves the vault:**
  - invites and notification emails to rehearsal users aren't sent. The worker skips them
    (`zm_worker/invites.py`, the `app.events` outbox in `notifications.py`), and the console lists
    what would have gone;
  - **connector steps never call out in rehearsal, even with a connection set.** Today `http_post`
    sends whenever `connections.load` finds its connection (`zm_worker/connectors.py:248`), and
    `email` sends to the address it resolves, connection or not (`connectors.py:281`). The worker
    runs every connector step (Part D), so one check there covers them all: in rehearsal it calls
    nothing and completes the step with a stand-in answer. The owner picks it per step in the
    Rehearsal tab: *done* with sample outputs (`preview_mock` values by output type; the default),
    *refused* (only with `on_error`), or *stop* for Attention, to be done by hand (#245). An email
    the step would have sent goes to the rehearsal outbox. `pdf_letter` runs as usual: it only
    makes a file;
  - a waiting event is "Mark received" by hand (`hooks.py`).

### C3. Change the flow and watch the app handle it

1. Edit the draft with the agent, as usual.
2. Publish v2 while rehearsing.
3. The Rehearsal tab shows the migration impact for the sample sites (`migration.impact`).
4. The owner can move them, or publish with "Move running sites" (#333), or leave them on v1.
5. Then open the app as the members: v1 and v2 sites side by side
   (`app.cases.release_version`), skipped steps offered for reopening, and fields v2 requires
   only where the owner decided they bind (#66).

A rehearsal log lists each release, move and sample batch.

### C4. Release

One button, **Release to client**. It opens a confirmation that lists the checks that stop it (#539)
and counts what goes:

- the rehearsal members (`app.users.rehearsal`) and their Operaton users;
- every case of every release (the process instances, cascade, and their `app` rows);
- imports, outbox rows and sample list rows;
- **run records of schedules and date rules** (`app.schedule_runs`, `app.date_rule_runs`). Their
  `started_case_id` is `on delete set null` (`0027_schedules.sql:18,31`), so a run would outlive
  its rehearsal case, and `_schedule_done` (`zm_worker/schedules.py:177`) would then skip the
  first real cycle.

While it runs, the client's stage is `releasing`. The worker's per-client jobs (schedules, date
rules, connector steps, reminders) serve only `rehearsal` and `live` clients, so nothing new
starts mid-purge; the engine's own timers go with their process instances.

Releases and the draft stay. The client's stage then turns `live`, and inviting the real client
admin opens. It runs as a worker step, idempotent and resumable like the `delete` step, so a crash
halfway finishes on the next pass.

### C5. After go-live

A live client's changes are tried with what already exists:
- the preview studio and personas;
- the sandbox's `check_publish` and `simulate_case`;
- the migration impact over the real cases before any move.

A full rehearsal of a live client (a temporary twin client, provisioned and deleted on demand)
is a later decision (D5), not part of this plan.

## 5. Part D: connectors now, and room for a catalogue

### What runs a connector step today

- The compiler makes a connector step an **external task** on topic `zm.<connector>`
  (`packages/compiler/src/zm_compiler/compile.py:106-108, 902-916`; `bpmn.py:351-355`). With
  `on_error` it adds an error boundary for `ZM_<connector>_FAILED` (`compile.py:111-113`).
- Our worker runs the three kinds: `http_post` (`zm_worker/connectors.py:248`), `email` (`:281`)
  and `pdf_letter` (`:359`). It refuses private and loopback addresses before any request (`:13`).
- No answer, 5xx, 408, 425 or 429: three tries, then an incident. 400, 409 or 422: the step's
  `refused` (the BPMN error `on_error` catches; without one, an incident). Anything else: an
  incident at once (`docs/TRANSACTIONS.md:76-102`).
- Each client's connections (URL and secret) are sealed in its vault (`zm_api/connections.py`).
  Inbound, a webhook event (`add_event`, `hooks.py`) resumes a waiting step, or someone marks it
  received.

### Operaton's own connector stack, studied

Operaton has `connect` modules (`http-connector`, `soap-http-connector`) and a connect plugin that
reads `<operaton:connector>` on service tasks (`engine-plugins/connect-plugin`,
`ConnectorParseListener.java:32-82`). It doesn't suit us:

- **Not in the image we run.** Operaton Run adds only the plugin and `connect-core`
  (`distro/run/core/pom.xml:37-40`); the HTTP and SOAP clients are test-scope in the plugin's pom.
  A connector step would fail with "No connector found" unless we add a jar to
  `configuration/userlib/`, which means a custom image.
- **Weak error handling.** A 4xx or 5xx answer returns normally, or throws an exception with
  `throw-http-error`, never a BPMN error (`AbstractHttpConnector.java:116-126`). Our `refused`
  path would need a script per step.
- **No test mode.** Only Java code can intercept a request (`ConnectorRequestInterceptor`).

**Decision (D7): keep external tasks and our worker as the one connector runtime.** It runs on
the stock image, needs no `area:engine` change, and gives one place for retries, secrets, the
address guard and the rehearsal switch (C2).

### Flowable, as the model for what comes later

From `flowable-engine` (open source, read for ideas only):

- **HTTP task:** method, URL, headers, body, timeout; `handleStatusCodes` turns chosen codes into
  a BPMN error, `failStatusCodes` fails the step, and the response can be saved as fields
  (`BaseHttpActivityDelegate.java:47-206`). Its HTTP client can be replaced, which is how
  Flowable mocks calls in tests.
- **Event registry:** inbound and outbound *channels* (JMS, RabbitMQ, Kafka, Camel; no AWS in open
  source) and *event definitions* (payload fields, which one correlates to a case, key detection,
  de-duplicated starts), deployed and versioned like models (`ChannelJsonConverter.java:71-83`,
  `InboundChannelModel.java`, `EventModel.java`).
- The **service registry** and the **AI connectors** in your screenshot are not in the open-source
  engine (Flowable Work, paid).

### Room left, nothing configured now

| Now | Later, without reshaping the schema |
|---|---|
| three kinds fixed in code (`zm_schema/connectors.py`) | a catalogue as data: kind, operations, typed inputs and outputs, a status-code → outcome map (Flowable's handle/fail codes); each kind one worker handler |
| a connection is a URL and a secret | auth kinds (API key header, OAuth client credentials); the "test this connection" call is built (#533) |
| inbound: webhook events | inbound channels (RabbitMQ, Kafka, SQS) feeding the same event definitions: key detection, case-code correlation, de-duplication |
| outbound: steps only | outbound channels: publish a case's stage or status change to a topic (SNS, Kafka) |
| rehearsal stand-in answers (C2) | the same switch serves a per-connection test endpoint or recorded answers |

The one rule now: anything new fits a step's
`integration: {connector, connection, inputs, outputs, on_error}` and runs as an external task, so
adding a kind never changes `workflow.json` or the compiler.

## 6. Part E: version changes, CMMN's lesson without CMMN

### The problem

- Each case stays on its release: stages are call activities with
  `calledElementBinding="deployment"`, and rule tables are DMN called with
  `decisionRefBinding="deployment"` (`bpmn.py:338-361`).
- Moving cases to a new release (`migration.py`) moves their position only. A decision the case
  already passed isn't taken again under the new rules, and a new step placed before its position
  is never reached; #333 lists those as `skipped_steps`.

### What CMMN offers

- **Operaton's CMMN won't help.** It is still in the engine, but the REST docs mark it "scheduled
  for removal in a future major release" (`engine-rest-openapi/.../lib/utils.ftl:2`), and it has
  no case migration.
- **Flowable's CMMN does re-check after a move.** Its sentries are an "if" condition on case data
  plus "on" parts (another item's lifecycle event). After a case migrates, the new definition's
  conditions are evaluated (`AbstractCmmnDynamicStateManager.java:125-160`), but only for work not
  yet started: a new step is created only when it is mapped or automatic creation is on, and
  completed work, decisions included, never runs again. An "on" part whose event happened before
  the move doesn't fire.
- **Flowable's BPMN migration re-checks nothing**, the same as Operaton's.

So the lesson: a step that should run *because of data* can be re-checked after a move, while a
step that runs *because a token passed* can't. We keep BPMN and Operaton, and make re-checking
explicit.

### What we take (no engine change)

1. **Keep data rules as the way steps are chosen.** `skip_if`, a stage's `run_if`, decisions and
   watches are already typed conditions on fields: our "if" parts. The procedure (Part A) prefers
   them.
2. **Facts we already have, kept only while their rule is unchanged.** Flowable carries a satisfied
   sentry part across a migration only when the rule's text is identical, and re-evaluates a changed
   rule on the case's current values (appendix). We need no new table for that:
   - each release's `workflow.json` holds its rules, so comparing two releases shows which changed;
   - the branch a case took is in `app.submissions` and the `m_<stage>` variables;
   - a rule table's outputs are in Operaton's decision history (history level `full`).
3. **Re-check before the move.** For cases about to move (`migration.impact`, `release_change.carry_out`, which replaced `auto_move` in #434), evaluate
   the target release's *changed* rules on each case's current values (`zm_schema.conditions.evaluate`;
   rule tables through the engine's decision evaluation):
   - a decision it passed now gives another outcome: flag "decision changed: was A, now B" on
     Running sites, with *keep* or *reopen the stage*;
   - a new step behind its position: *would run* (its condition holds) or *skipped by its rule*.
     Only the first is offered for reopening, which narrows #333's `skipped_steps`;
   - a case whose decision would now come out differently isn't auto-moved; it waits for a person
     (D10).

   Not with Operaton's conditional events: they don't pass from a case into its stages, and a
   non-interrupting one fires again on every change (appendix).
4. **Show it before anything moves.** `migration.impact` gains, per case, the decisions that would
   change and the steps that would run, so the owner decides with the numbers. In rehearsal (C3)
   it runs on the sample sites first.
5. **Rule tables stay pinned.** As an option, not the default: a rule table marked "applies to
   running cases" is compiled with `latest` binding (Operaton's default when none is set,
   `BaseCallableElement.java:79`), so an updated table reaches running cases without moving them.
   PRODUCT.md says running sites stay on their version, so this is decision D8.

## 7. Order of work

Filed on 2026-12-16 as spec issues (`.github/ISSUE_TEMPLATE/zm_spec.yml`), milestone Sprint 3 — Final.
Each issue's acceptance criteria carry the Operaton conditions from the appendix.

| Issue | What | Area | Size | Depends on |
|---|---|---|---|---|
| #350 | `coverage()`: every flow has its list page, case page and nav item; `next_steps` tool | agent, backend | M | |
| #351 | `add_object_views`, `add_department_page`; `add_flow` and `import_fragment` call them | agent | M | #350 |
| #352 | schema v6 `brief`, `set_brief` / `get_brief` | backend, agent | M | #350 |
| #353 | phases in `next_steps`; method and MCP prompts use it | agent | M | #350, #352 |
| #354 | proof records `app.draft_checks` and the path rule | agent, backend | M | #350 |
| #355 | import API: value mapping, template sheet, grouped problems | backend | M | #346 |
| #356 | import wizard 1/2: file, columns per field, values | frontend | M | #355 |
| #357 | import wizard 2/2: one choice per status, dates, dry run | frontend | M | #356 |
| #358 | client stage rehearsal/releasing/live; everyone in a rehearsal is a rehearsal user | backend, frontend | M | |
| #359 | rehearsal cast from personas, test password, Rehearsal tab | backend, frontend | M | #358 |
| #360 | sample sites through the import path | backend, frontend | M | #359 |
| #361 | rehearsal outbox: mail isn't sent | backend, frontend | S | #358 |
| #362 | Rehearsal tab: version changes and log | frontend | S | #359, #360 |
| #363 | Release to client: purge vault and engine | backend, frontend | L | #358 |
| #364 | connectors never call out in rehearsal; refusals follow the running definition | backend, frontend | M | #358 |
| #365 | ADR-004: connector runtime and room for a catalogue | docs | S | |
| #366 | re-check rules on a move (impact) | backend | M | |
| #367 | Running sites: settle changed decisions, reopen only what would run | frontend, backend | M | #366 |
| #368 | rule tables that apply to running cases (`latest`), only if D8 | backend | S | #366 |

- #350 and #351 alone stop the missing-page class of bug, and can ship first.
- #364 ships with #359, so the first rehearsal can't reach a real system.
- #366 and #367 help every live client now.
- The plan's earlier "decision records" issue was dropped: see Part E, point 2.

## 8. Decisions to make

| | Question | Proposed |
|---|---|---|
| D1 | Brief inside `workflow.json` (undo, log, diff for free) or its own table | inside, schema v6 |
| D2 | A flow without its list page or case page: error or warning | error (templates already pass) |
| D3 | Rehearse in the client's own vault before go-live | yes |
| D4 | After Release, release numbers continue, or restart at v1 | continue (history stays true) |
| D5 | Rehearsing a live client's change: preview and sandbox now, or a twin client | preview and sandbox now; twin later if needed |
| D6 | One shared test password, or one per member | one, rotatable |
| D7 | Connector runtime: our worker on external tasks, or Operaton's connect plugin | our worker (stock image, one rehearsal switch) |
| D8 | Rule tables that apply to running cases (`latest` binding) | not by default; opt-in per table later |
| D9 | A connector step's default answer in rehearsal | done, with sample outputs |
| D10 | A case whose decision would now come out differently, on auto-move | held for a person, not moved |

## 9. Out of scope

New blocks or layouts; real connector endpoints; a connector catalogue, channels and queues (room
is left in Part D); CMMN; Operaton changes (no `area:engine`); tenant isolation inside a vault.

## 10. Appendix: research behind Parts D and E

Flowable at `github.com/flowable/flowable-engine` `f89d456` (2026-12-14); Operaton at `rev:v2.2.2`
(the spots checked are the same at `main`). `CE/` = `modules/flowable-cmmn-engine/src/main/java/org/flowable/cmmn/engine/impl/`,
`E/` = `engine/src/main/java/org/operaton/bpm/engine/`, `R/` = `engine-rest/engine-rest/src/main/java/org/operaton/bpm/engine/rest/`.

### Flowable CMMN after a migration

- **A condition is re-checked on every evaluation pass; an event fires once.** A sentry's if-part
  is re-evaluated on every pass, while an on-part fires only on its event
  (`CE/agenda/operation/AbstractEvaluationCriteriaOperation.java:470-586`). Passes run after
  variable changes and after every command until stable (`interceptor/CmmnCommandInvoker.java:165-200`).
- **A fact is dropped when its rule changes.** Satisfied parts are rows in
  `ACT_CMMN_RU_SENTRY_PART_INST`. On migration a row is kept only if the target criterion's
  if-part text is identical (:740-787); otherwise it's deleted (:643-650) and the rule is
  re-evaluated on current values.
- **Migration runs one criteria pass, over work not yet started.** The order is pre-upgrade, the
  moves, one `EvaluateCriteriaOperation`, then post-upgrade (`CE/migration/CaseInstanceMigrationManagerImpl.java:287-342`,
  `CE/runtime/AbstractCmmnDynamicStateManager.java:125-160`). The pass only looks at work not yet
  started (:227-248): **completed work, decision tasks included, never runs again**, and an event
  that happened before the move never fires.
- **New work appears only by mapping.** It comes only from explicit mappings or
  `enableAutomaticPlanItemInstanceCreation` (:445-484), and a mapping can carry a per-case `condition`.
- **BPMN migration re-checks nothing.** Flowable's own BPMN migration only moves executions and
  continues them (`modules/flowable-engine/.../impl/dynamic/AbstractDynamicStateManager.java:460-644`).
- **CMMN is no fix for us.** Operaton's own CMMN is marked for removal in its REST docs and has no
  case migration.

### Operaton compatibility of the planned changes

| Change | Verdict | Condition (in the issue's criteria) |
|---|---|---|
| Re-check, then reopen with modification (#366, #367) | safe with conditions | A called child is only re-attached, not migrated (`MigratingCalledProcessInstance.java:42-60`), so children get their own plans. Modify the **child** instance (`ActivityBeforeInstantiationCmd.java:68-72`), with start and cancel in **one** request (`ModifyProcessInstanceCmd.java:69`). Never restart a running call activity, which creates a second child. |
| Decision facts from history (#366) | safe | Decisions are recorded only at history level `full`, which we run (`HistoryLevelFull.java:38-41`), per stage instance (`HistoryDecisionEvaluationListener.java:57-86`). Gateways leave no sequence-flow id in history (`HistoricActivityInstanceEventEntity.java:36-64`), so branches come from our data. |
| Conditional events as the re-check | don't use | They pass down from the scope that changed, never from a case into its stages (`ExecutionEntity.java:1747-1760`); a non-interrupting one has no fired-once guard (`BoundaryConditionalEventActivityBehavior.java:43-51`). |
| `latest` rule tables (#368) | safe with conditions | `latest` is resolved per evaluation, rehearsal deployments included (`CallableElementUtil.java:133-157`). A changed output fails the mapping (`SingleResultDecisionResultMapper.java:36-47`) and becomes an incident, so the table's shape must stay fixed. |
| Stand-in connector answers (#364) | safe with conditions | An uncaught `bpmnError` **ends the branch silently** (`BpmnExceptionHandler.java:104-138`; the flag that changes this is off, `ProcessEngineConfiguration.java:370`). So refusals follow the task's own process definition, not `app.cases.release_version`. |
| Rehearsal purge (#363) | safe with conditions | Delete roots only (`rootProcessInstances`), with `skipSubprocesses=false` (`PvmAtomicOperationDeleteCascade.java:60-66`). History is deleted separately, process and decision history apart (`HistoricProcessInstanceManager.java:85-104`). Permissions granted to a deleted user stay (`AuthorizationManager.java:458-467`). Pause the worker first. |
| Many releases while rehearsing | safe | `deployment` binding stays within its release (`CallableElementUtil.java:94-96`). `deploy-changed-only` stays false. |
| Operaton's HTTP connector (Part D) | not used | Run ships only `connect-core` (`distro/run/core/pom.xml:37-40`); a 4xx or 5xx never becomes a BPMN error (`AbstractHttpConnector.java:110-126`). |

