# Z-Matrix — product spec (overrides the blueprint where they differ)

Decided by Adi, 2026-10-09. The blueprint (`platform/docs/BLUEPRINT.md`) still holds for architecture, isolation, Operaton usage, compiler, forms, KPIs. This file decides **who does what** and **what clients may change**.

## Two surfaces, never Operaton's UI
| Surface | Who | Entry |
|---|---|---|
| **Owner console** | Us — platform owners/admins | Owner landing page (separate domain/path), owner login |
| **Client app** | People of one client company | Client landing page → **workspace code** (issued by us) → email + password |
Operaton's Tasklist/Cockpit/webapps are never shown to anyone outside our ops team. Every client screen is drawn by our shell.

## Owner console (us)
1. **Create client** — name, workspace code (we issue it), template. No public sign-up.
2. **Provision** — the worker creates the client's own Supabase project + its own Operaton on Railway, registry row, nothing manual.
3. **Configure with the agent** — we describe the client's flow on screen; the agent (Claude API, `claude-opus-5-5`) turns it into the client's draft **`workflow.json`**: departments/levels, flow and approvals, forms (fields), document types, apps/pages, KPIs. Typed tools, logged patches, undo. Configure shows the draft's flows on a **canvas** (flows, stages, steps, and how one flow opens another) beside the agent, marks what changed since the live release, and downloads the whole draft as JSON. The canvas edits nothing itself: picking a step, "Add" and "Link two flows" write a message the owner sends to the agent.
4. **Choose look** — pick one of our pre-built **theme presets** and the client's **default accent** (see UI below). No custom CSS, components or layouts.
5. **Preview → publish** — before that, the agent proves the draft on a sandbox engine. Proof lists every way a case can go through it (each branch, route and button that jumps; each skip rule and conditional stage, both ways; each reject and send-back; a stage started by another stage's step, and what happens when that step can't be done), and only ways a case can really take. Publish names those not proved yet, and goes on. It also says, in plain words, everything the release would change: people and access, flow, forms, deadlines, pages (#538). Then a person clicks Publish; the compiler deploys release vN to that client's Operaton and stores UI config in that client's database. Running sites stay on their release unless moved: a publish with **Move running sites** opens a **release change** with the defaults, and the owner (Running sites) or the client admin (Needs attention) opens one later. One release change says which sites move and, per changed rule, whether their sites stay, move keeping what was decided, or (owners only) move and redo the stage. The worker carries it out pass after pass: sites that can't move yet but will on their own (past a step the new release dropped, or once their other lane finishes) move once they can; the rest are listed with why. A site moved with a changed decision shows in its activity what was kept or redone, and who chose it (#434).
6. **Invite the client admin** by email (the one person per client who manages people).
7. **Review change requests** from clients (fields, document types, changed flows — see below), drawn on the canvas over the version they were made on. A changed flow goes in the draft with one click; the others are applied via the agent. Then approve and publish a new version.
8. **Monitor** — per client: number of user accounts (active/invited/deactivated), sites in progress, last publish/version, health of its Operaton and database. Counts and status only — owners don't browse a client's business data.

## Client app (per client, isolated)
- **Login:** landing page → workspace code → email + password. The code picks the client vault (its Operaton, database, bucket); a user exists only inside that client.
- **Client admin** (designated by us): invites people by email, assigns department + level, deactivates people. Sees the whole live workflow on the **Workflow** page, read-only, and downloads it as JSON. Cannot change the flow, forms or UI; can ask us to (below). Also owns **the work a release change leaves behind**, on **Needs attention**: steps no one can take, grouped by cause (fix it in People, give them to a person, or offer them to a team; #423), and missing details nobody fills in (fill them in, give them to a person, or waive them for a site with a reason; #424). Also moves sites still on an older release to the live one (#434): which sites, and for each changed rule leave them or keep what was decided; redoing a stage stays ours. Repairing a case and reopening a stage stay ours.
- **Org changes between releases** (#332, #422): people move with the release's org moves, and so do their steps, including steps that sites still on an older release create later. What no move covers is the client admin's to settle (above).
- **Everyone else:** sees only what their department, level and scope allow; does tasks, fills forms, uploads documents, approves/rejects/sends back.
- **Change requests** (client admin): "add field", "rename field label", "add document type", "make field required/optional", "add select option", and "change the flow" (stages, steps, approvals, forms), drawn on the Workflow page. Submitted in the app → queued in the owner console → reviewed by a human → applied by us → new version. Nothing a client submits goes live without our review.

## What clients can vary: data, not design
- **Fields and document types are the main flexibility.** Each template ships **default fields/document types enabled up front** plus an **optional catalogue** that can be switched on by request.
- **Versioned and additive.** Example: v1 has `city`; v2 adds `state` and `district`. Rules:
  - adding fields/document types/options = new version, existing records keep their values, new fields are empty (or defaulted) on old records;
  - renaming changes the label, never the stored key;
  - removing = hide from new forms, keep stored data;
  - type changes or making a field required for running sites need an explicit migration decision in the owner console (default: required only for new sites);
  - with "running sites too", a site moved past the step that asks for the field is asked for it as **missing details**: in parallel with its other work, of the people who do that step in the live release, marked apart from normal steps. It holds up the site only when a rule still ahead reads the field (#424);
  - every form submission stores the release/version it was made on.
- Field types come from the fixed catalogue in blueprint §09; clients choose among them, never invent one.
- **What makes a case unique (#481).** The case code always is. Each flow may also name fields no two cases may share (a CA code; an address and city together): `unique` in `workflow.json`, set with `set_unique`. The client's database enforces it on every way a value gets in: start, step, correction, missing details, import, event, connector. The live release's rules bind every case, whichever release it runs on. A rule refuses a second holder, or warns and has an approver accept it with a reason. Cases that already clash when a rule is published are listed for the owner, who corrects them or keeps them as they are.

## UI: one look on Mantine, a preset per client, colours per user (D19, ADR-001; D19a)
- **One uniform UI** for every client, built on **Mantine 9** (`@zm/ui`): the same components, layouts and forms everywhere.
- **Per client:** one of our pre-built **theme presets** plus a **default accent**, chosen by us in the owner console. Since D19a (2026-12-08, `docs/decisions/D19a-looks-v2.md`) a preset is a **complete look**: it may set the palette (neutrals, page canvas, default accent, and optionally its own menu and highlight colour), a display font, the surface of panels (`flat`, `layered`, `glass`), the page background (`plain`, `grid`, `dots`, `grain`, `glow`), the default scheme, density and motion level. Presets never change components or layouts.
- **Brand is content, not look (S3-39):** a client's logo, square mark and photos live in `apps.brand`, by key, and the shared components draw them in fixed slots (the sidebar, sign-in, page heroes). They never set colours, fonts or styling, and nothing is taken from them (no colours extracted from a logo); without them the shell draws a generated mark and the preset's pattern in the look's own colours. A client's look is still only its preset and accent (D19a).
- **The look catalogue** (S3-38): `quartz` (the default), `warm`, `espresso`, `linen`, `midnight`, `forest`, `saffron`, `graphite`, `sage`, `plum_noir`, `harbor`, `rose`, and from the Coolors palettes (with their own menu colour) `black_gold`, `midnight_sky`, `orange_sunset`, `summer`, `harmony`, `minty`, `earthy_tones`; each one's intent, palette, do and don't in `packages/zm-ui/presets/<key>/DESIGN.md`. Every look is AA in light and dark (`theme.test.ts`); only its own display font loads; ₹ always draws from the look's fonts or Inter. Clients don't make their own palettes.
- **Per user:** only colours, i.e. light/dark/auto and an accent from a curated set (like dark mode), kept per user.
- **The case (site) is the central object** of the client app: My work grouped by site, a Sites list, and a Site page with a stage tracker, its tasks and approvals inline, and its history.
- **Layouts** are two fixed screen types with named regions: `standard` and `case`. Login, people admin and the owner console are fixed routes.
- **Blocks** (task inbox, sites table, stage tracker, KPI tiles, activity…) sit in layout regions; the agent places and configures them per client in `workflow.json` through their manifests. Manifests carry no styling props: the agent decides *what* is shown, never *how it looks*. Each manifest also says which props name a field, flow, stage, status, list, KPI or image: a draft with a name that doesn't exist is refused, naming the page, the block and the nearest name, and a field a page shows can't be removed until it is taken off that page (#469).
- **Impeccable** (impeccable.style) is an optional **development-time** design audit for our presets and components. It is not loaded into the client app.

## Agent scope
- **Owner console:** the full agent, which edits a client's draft — we talk to it per client.
  - One batch can set up the whole organisation (#536): departments, levels, roles, flows and forms, removals and moves included. It is all or nothing and one undo. What it removes, and who holds a level that goes, is checked once on the end result.
  - A draft may hold a flow or a stage that is still empty, so no placeholder steps are needed. The Steps phase stops on it, and Publish, preview and the sandbox refuse it.
- **Client app (#63):** a restricted assistant for the client admin on the Change requests page. The admin describes a change in their own words, and Claude drafts it as change requests of the kinds above, checked against the published release. It has no other tool. It never edits a draft, sends a request or stores anything. The admin checks each draft and sends it, and we review it like any other request. When the description is unclear, or asks for something no request kind covers, it answers in words. Rate-limited per admin.
- **Client app, Workflow page:** the admin asks for a changed flow, and a restricted assistant draws it on that admin's **private copy** of the live workflow, with the agent's own flow, step, form and rule tools and nothing else: no departments, roles, people, pages, templates or looks, no client data, and it never touches the draft or the live workflow. The admin looks at it on the canvas, then sends it as a "change the flow" request or throws it away.
- **The admin's own Claude:** the AI assistants page gives an admin a personal token for `/app/mcp`, the same tools on the same private copy, plus checking it, sending it as a request and listing their requests. It ends when the token is revoked or the person stops being an active client admin.

## Deltas vs. the blueprint
| Blueprint | Now |
|---|---|
| Client signs up, platform admin approves (S2-01) | We create clients in the owner console; workspace code issued by us |
| Business admin configures with the agent (S2-06/S2-07) | **We** configure with the agent in the owner console |
| Client admin owns flow, people, KPIs | Client admin owns **people**, **change requests** and the **work a release change leaves behind** (#423, #424), not the flow; a change request can be a whole changed flow, drawn with a restricted assistant, and it still goes live only through our review and publish |
| Agent places blocks + sets accent | Agent places blocks; look = client theme preset + default accent on fixed layouts, colours per user |
| Theme packs per client (this file, 2026-10-09) | Mantine presets + per-user colours; site-centric client app (D19, ADR-001, 2026-10-15); a preset is a complete look from a fixed catalogue (D19a, 2026-12-08) |
| — | New: change-request queue with human review; field/document-type versioning rules; per-client account counts in owner console; client landing with workspace code |
