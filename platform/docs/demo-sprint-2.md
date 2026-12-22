# Sprint 2 demo: run-book

About 15 minutes. One client, Matrix Retail. The owner changes its process with the agent and publishes. Its client admin invites a person and asks for a change. The owner ships that change, and the site started before it keeps its old answers. Uses `scripts/demo_s2.py` (#49).

Version numbers below are for a client with no release yet. After a [reset](#reset) they carry on (v3, v4, …); read vN as "the one just published".

## Before (the day before, once)
Rehearse on test before production (`docs/ENVIRONMENTS.md`). These steps assume the client was created from the **Matrix Retail** template, is `Ready` in the owner console, and is live. A client created since #358 starts as a rehearsal: release it first (**Rehearsal** → **Release…**), or step 7 answers "Release the client first".
1. **Demo users.** Run `railway run uv run zm-api users seed --client <slug> packages/templates/matrix-retail/demo-users.json`. It prints each new user's password once.
2. **Users file.** Put the passwords in `platform/.demo-users.json`, as in the [Sprint 1 run-book](demo-sprint-1.md#before-the-day-before-once). It's gitignored: never commit it or paste it into chat or an issue.
3. **Agent.** The API needs its `ANTHROPIC_API_KEY`. Send one message in the **Configure** tab to check. Without it the assistant answers "The assistant isn't set up". Your own Claude on **AI assistants** (`/mcp`) can make the edits for steps 1 and 2, but not for step 11: edits made there aren't linked to a change request, so **Approve** stays disabled.
4. **Dry run.** Do every step below against the clock, then [reset](#reset). Record the time in #49.

To rehearse on your laptop instead, `scripts/local-run.sh` gives a Matrix Retail client (`pilot-local`, workspace code `PILOT-LOCAL`) with the demo users. Its sign-ins are in `.local-credentials`. Run the seed with `API_BASE_URL=http://localhost:8000`.

## Show
Have two browser windows ready: the owner console, and a private window for the client app. The private window keeps the two sign-ins apart.

| # | Who | Where | Do | Expect |
|---|---|---|---|---|
| 1 | Owner | Console → **Clients** → Matrix Retail → **Configure** | Send: `Legal has 3 levels. Add a Fire NOC upload to the Legal due diligence checklist, approved by Legal L2.` | The agent answers, with a chip for each edit. |
| 2 | Owner | Same tab | Click **Undo last change** (top right). Ask the agent to make that change again. | An **Undone** chip names the change, then a new chip appears. |
| 3 | Owner | **Overview** → **Theme preset** | Pick **Espresso**. | The draft's look changes. Nothing is live yet. |
| 4 | Owner | **Configure** → **Preview as** → pick Legal L1 → **Preview** | Look around. | A new tab: `Preview — draft of Matrix Retail as Legal L1`, with sample sites. Legal L3 is in the persona list. |
| 5 | Owner | **Publish** → **Publish** | Read the changes, **Pass…** each check that stops it with a reason (the paths not proved yet), and confirm. | `Release v1 is live.`, or **Published, with warnings** listing what was passed. Both mean v1 is live. |
| 6 | You | Terminal | Run the [seed](#seed-the-site). | It prints the site's code, for example `MX-0001 (Indiranagar) runs on v1`. |
| 7 | Owner | **Overview** → **Invite client admin** | Email `client.admin@matrix-retail.demo`, name `Client admin`. Click **Copy link**. | The link shows once. |
| 8 | Client admin | Private window: the link | Set a password (12 characters or more). | Signed in, with **People** and **Change requests** in the menu. |
| 9 | Client admin | **People** → **Invite person** | `priya@matrix-retail.demo`, Priya. **Add department**: Legal, L1. **Send invite**. | Priya is listed as Legal L1, **Invited**. Leave her invite unopened. |
| 10 | Client admin | **Change requests** → **Request a change** (top right) | **Add fields to a form**, form **Site**. Field 1 `State`, **Add another field**, field 2 `District`, both text. **Send request**. | `Site: add State (text), District (text)` is **Submitted**. |
| 11 | Owner | Console → **Change requests** → `Add State, District to the start form` | Click **Edit with assistant**. Send: `Apply this request. Keep both fields optional.` | Matrix Retail's **Configure** opens with the assistant. Two new fields show as chips. |
| 12 | Owner | **Change requests** → the request | Click **Approve**. | **Approved**, `The next publish ships it.` |
| 13 | Owner | Matrix Retail → **Configure** → **Publish** | **Untick Move running sites to this release** (it's on by default), then **Publish**. | `Fields: added district, state`, then v2 is live. The request is **Shipped**. |
| 14 | Client admin | **Sites** → the site from step 6 | Open it. | City is `Bengaluru`. State and District say `— added in v2`. |
| 15 | BD L1 | Client app: sign in, then start a new site | Fill the form. | It asks for State and District. |
| 16 | Owner | Console → **Clients** | Look at Matrix Retail's card. | 1 invited, 1 more active (the client admin), last release v2, Operaton and Database up. |

Use the exact emails in steps 7 and 9: the reset removes only those two people.

## Seed the site
After step 5, from `platform/`:
```bash
API_BASE_URL=https://<api domain> uv run python scripts/demo_s2.py --client <workspace code>
```
It exits 1 with a reason if the users file or a sign-in is wrong, or if the live release already asks for State or District. Run it again and it says `unchanged` with the same site: it starts a second one only after the next publish.

## If something goes wrong
| What | Do |
|---|---|
| The agent is slow, declines or edits the wrong thing | **Undo last change**, then send the step's message again. Steps 5 to 16 work without step 1's edits. |
| **Publish** stays disabled | The line below it gives the reason. Ask the agent to fix it. |
| **Approve** stays disabled | No edit is linked to the request: go back to **Edit with assistant** and send the message there, not in another chat or on **AI assistants**. |
| Step 14 shows the site on v2 | **Move running sites** was left ticked in step 13. The demo still works: the site keeps `Bengaluru`, and State and District are empty. |
| The invite link was closed before it was copied | Invite the same email again. The new link replaces the old one. |
| The seed says the form must not ask for State or District yet | An earlier run was published. [Reset](#reset), publish, and seed again. |

## Reset
From `platform/`. It asks first, and works only on a client made from the Matrix Retail template.
```bash
railway run uv run python scripts/demo_s2.py --client <workspace code> --reset --owner <your owner email>
```
- **Changes:** the draft goes back to the template (**Undo last change** reverts it). The two people from steps 7 and 9 are deleted, with the change requests they sent.
- **Keeps:** releases, sites and the seeded demo users.
- **Then:** the live release is still the last run's. Start the next run at step 1: its step 5 publishes the template again, without State and District.
- **Again:** a second reset changes nothing and says `unchanged`.

State and District stay in the draft as hidden fields, because a published field is never deleted. The next run's fields get new keys and the same labels.
