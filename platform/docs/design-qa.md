# Design QA sign-off (S2-19, S1-19, #59)

What the agent can place, and what people see, reviewed in every theme preset, light and dark. The Z-Matrix kit is a visual reference only (D19).
**Signed off on 2026-12-01 for batch 1: no open P1.** Batch 2 is pending its own CI run (below).

## How it was reviewed

1. **Automated gate, CI job `design-qa`** in four shards (`pnpm --filter @zm/e2e design`, `e2e/design/qa.spec.ts`). It runs Chromium against the dev previews, which draw from fixtures with no API:
   - `/dev/ui`: every `@zm/ui` component, `@zm/forms` on compiled forms, and Mantine inputs;
   - `/dev/layouts`: the `standard` Sites page and the `case` page, each tab in turn, and the design library on client pages (`?new=home` and `?new=sites`; `cities`, `find` and `empty` to look at by hand).

   Each page is checked in **every preset × light/dark**, each in its own default accent and more: `quartz` in **every accent**, every other look in three accents taken in turn round the list (S3-38: 12 looks × 15 accents would be 360 page loads per view; `theme.test.ts` proves each accent's contrast on every look numerically). The lists come from `catalogue.json`, so a new one is checked at once. A look that starts dark is checked in light too: the suite picks the scheme as a person would. Each page first proves it drew: its own content, in the scheme and accent asked for. Then:
   - axe-core's WCAG 2.0/2.1/2.2 A and AA rules, colour contrast included (the jsdom unit tests can't compute contrast); contrast axe can't decide (text over an overlap or gradient) is reported with the run for a look by eye;
   - any serious or critical finding fails;
   - no sideways page scroll at 375 px and 768 px, on every tab, and nothing running off the screen except inside a box that scrolls (quartz, light: the layout is the same in every look).

   The screenshots, one per preset and scheme, upload as the `design-qa-1` … `design-qa-4` artifacts, one per shard.
2. **Live pass, CI job `zm-e2e`** (`e2e/tests/look.spec.ts`, and `import.spec.ts` for the Import wizard). It runs against the real API, in light and dark, under the same axe rules:
   - the client app: the landing page and login, My work, the Sites list, and a case with a task's form open;
   - the client admin's **Import** wizard: each step from the file to the statuses (#356), stepped through by keyboard with a visible focus;
   - the owner console: the clients list and a client's **agent dock**, then the **preview** the dock opens.

   The screenshots upload as `design-qa-live`.
3. **By eye:** every screenshot from the two runs above, for what a rule can't judge: layout, hierarchy, wording, raw ids and spacing.

Batch 2 is covered from its own PRs, which add it to the dev previews:
- the checklist, line items and computed fields, plus the `stage_pipeline`, `flow_map` and `document_checklist` blocks (#53, PR #200);
- the ApprovalBar (#52, PR #199).

This PR's own CI runs the gate on batch 1 only: those screens aren't on its base. Batch 2 is **pending**, signed off once the `design` step passes on it in CI: for the ApprovalBar, `main`'s run once this PR lands (#199 merged first); for #200's screens, #200's run once it has this PR merged in. The batch-2 fixes below (findings 6, 7 and 9) are in those PRs' code.

## Severity

| | Meaning |
|---|---|
| **P1** | Fails WCAG 2.2 AA, or something reads wrong or is unreadable. Blocks sign-off. |
| **P2** | A visible defect: shows a raw id, looks broken, or works but confuses. |
| **P3** | Polish. |

## Findings

| # | Where | Preset · scheme | Finding | Sev | Status |
|---|---|---|---|---|---|
| 1 | Everything that draws `dimmed` text: descriptions, captions, field labels in show panels, secondary lines | all · light / dark | 3.3:1 in light, 4.0:1 in dark; AA asks 4.5:1 | P1 | **Fixed**: `zmCssVariablesResolver` (theme.ts). `dimmed` is halfway between the neutrals' shades 6 and 7 in light, and 70% of the way from dark's 2 to 1 in dark: at least 4.5:1 on every page, panel and hovered-row surface of both presets. It's taken from each preset's own palette, so warm stays warm. Pinned by theme.test.ts. |
| 2 | Warning tone: `StatusPill tone="warning"`, `Notice tone="warning"` titles, the preview banner | all · light | Orange 9 on its light fill: 3.6:1 | P1 | **Fixed**: the light-variant text is orange 9 taken 30% toward the darkest neutral, 5.5:1. Pinned by theme.test.ts. |
| 3 | `AppFrame` account button | all | Its visible text (the avatar's initials) isn't in its name, "Account: …" (WCAG 2.5.3 label in name) | P3 | **Kept as is.** The initials are decoration: they're now `aria-hidden` and the name moved into visually hidden text, which gives the same accessible name as the `aria-label` did. A voice-control user says "click Account". |
| 4 | `case_table`, `task_inbox` | all | Case codes wrapped mid-code ("MX-" / "0001") | P2 | **Fixed**: codes don't wrap. |
| 5 | `case_header` (fields and title), `case_table`, `case_fields` | all | A start-form select's stored id showed ("btc_cafe") instead of its label ("BTC Cafe") | P2 | **Fixed**: `startFieldText` reads the label from the flow's start form. A multi-select shows its labels joined. A select filled in a later task's form (none in the templates' start-field sections today) would still show its id; the API sending labels with the case's sections would cover it. |
| 6 | `flow_map` (#200) | all | Arrows looped from each stage's bottom into the next one's top, though the columns run left to right; edit handles showed on a read-only map; no arrowheads | P2 | **Fixed in PR #200**: arrows leave a stage's right side and enter the next one's left, with arrowheads; handles hidden. |
| 7 | `flow_map` (#200) | all · dark | React Flow's edges, background and attribution stayed light | P2 | **Fixed in PR #200**: `colorMode` follows Mantine's computed scheme. |
| 8 | Client app, preview banner | all | The banner sat flush against the page heading | P3 | **Fixed**: space below it. |
| 9 | ApprovalBar comment hint (#199) | all | "Required to send back to statutory licences or send back to due diligence or reject" | P3 | **Fixed in PR #199**: "Required to send back or reject". |
| 10 | `/dev/layouts` | all | A red "x" under each file slot: the fixture didn't answer the file versions request | P3 (preview only) | **Fixed**: the fixtures answer it. |
| 11 | `/dev/ui` show panels | all | Raw keys (`fssai_no`) as labels; the API always sends labels, so the sample data was at fault | P3 (preview only) | **Fixed**: the samples carry labels as the API does. |
| 12 | `case_table` with 7 columns beside an `aside` column (the `/dev/layouts` Sites page) | all · 1280 px | The table scrolls sideways by about 15 px; the "Days in stage" header wraps to three lines | P3 | **Fixed (#731).** `standard` has a region `below`, across the page: a wide table goes there instead of beside an aside. A page that keeps it in `main` scrolls as before. |
| 13 | `flow_map` on a `standard` page with many stages | all | `fitView` zooms out, so stage names get small | P3 | **Open.** The text list beside it says the same for screen readers. |

## Signed-off list

Every item below was reviewed in **quartz** and **warm**, each in **light** and **dark**, with all 8 accents for the automated checks. ✓ means no open P1 or P2.

| Area | Items | Light | Dark |
|---|---|---|---|
| Presets | quartz, warm (`PresetPicker` live previews) | ✓ | ✓ |
| Accents | slate, blue, indigo, teal, green, copper, plum, pink | ✓ | ✓ |
| `@zm/ui` | AppFrame (nav, badges, collapse, account menu), AppearanceMenu, AuthCard + SignInForm, DataTable (rows, loading, empty, error), InviteLink, Notice, Num, PageHeader, PresetPicker, StageTracker (full, compact), StatusPill (all tones) | ✓ | ✓ |
| `@zm/forms`, batch 1 | text, textarea, date, number, currency, select, yes/no, person picker, document slot, show panel, outcome buttons, comment rule | ✓ | ✓ |
| `@zm/forms`, batch 2 (PRs #199, #200) | checklist, line items, computed; ApprovalBar (send back to a chosen step, reject with reasons) | pending #199/#200 | pending #199/#200 |
| Blocks, batch 1 | kpi_strip, case_table, task_inbox, case_header, case_fields, case_tasks, case_activity | ✓ | ✓ |
| Blocks, batch 2 (PR #200) | stage_pipeline, flow_map, document_checklist | pending #200 | pending #200 |
| Layouts | `standard` (hero, main, aside), `case` (header plus the Overview, Tasks and Activity tabs; the Documents tab is pending #200) | ✓ | ✓ |
| Client app (live) | landing and login, My work, a list page, a case with its task form open | ✓ | ✓ |
| Agent dock (live) | the owner console's clients list, a client's Configure tab as it opens: the empty conversation, mode, Undo, Publish, Preview as | ✓ | ✓ |
| Preview (live) | the client app as a role, with the preview banner | ✓ | ✓ |

**Not covered by the gate:** the dock's streamed replies, change chips and error states (the live pass sends no message: CI has no model key; the console's unit tests run axe on them in light and dark, without contrast). Open menus and popovers (the Send back menu, the Reject reasons, the appearance menu). axe checks what is drawn, and these are drawn only when opened. They use Mantine's own Menu and Popover on the same tokens; the unit tests check their roles and names.

## Keeping it signed off

Both checks run on every PR that touches `platform/**`.
- A new component, block, field type or layout region is reviewed by adding it to `/dev/ui` or `/dev/layouts`; a new case tab is picked up automatically.
- A new preset or accent goes into `PRESETS` / `ACCENTS` and into the suite's lists (`e2e/design/qa.spec.ts`).
- Colour fixes go in `packages/zm-ui/src/theme.ts` only. `theme.test.ts` pins every contrast the gate found.
