# Setting a client up: the procedure

For a new client, from an empty draft to Release. It is served by `get_procedure` and as
`zm://procedure`; `next_steps` names its version. A named change to a client that is set up needs
none of this.

## How a session goes

`next_steps` reads the saved draft and says where the setup is. `session.part` is the open part of
the brief, `session.ask` what is left to ask in it. Nothing is kept anywhere else, so after a
refresh, or in a new conversation, call it and go on from there: never start over, and never ask
again what is settled.

For each part, in order:

1. **Ask** everything in `session.ask` in one message, numbered, each with its `default`, so that
   "yes" settles it. Put it in the client's words, and make the default fit what you know. Save
   nothing yet: `session.ask` still has the questions after a refresh. Only a question of your own,
   which it doesn't have, is recorded as `open`.
2. **Read the answers back** in plain words: what will be built, which defaults were taken, and
   anything that would be removed. Ask again only where an answer is unclear. Wait for a yes when
   something would be removed or you had to guess; else go on.
3. **Save one batch**: one `apply_batch` with the part's edits and one `set_brief`, each answer
   under its question's `id`: `answered` or `default`, or `not_needed` where it isn't compulsory,
   with the owner's words and the draft paths it became in `refs`.
4. Call `next_steps` again. The next part opens.

What the owner has said already is an answer: hold their first message against every part, record
what it settles, and ask only for the rest. When their words settle a part, go straight to the next
one, and say what you took from them. "Yes" takes every default you offered. "That's everything" or
"build it" takes the defaults of all parts that are left: record them as `default`, and say which.

Going back is always allowed: change the earlier answer and the draft together, in one batch, then
go on from the part `next_steps` names.

Something the owner wants that a draft can't hold yet, or wants in a later release, is an item of
its own with the state `later` and their words as the answer. Say what will happen instead for now.
Never invent a setting for it.

## The parts

**1. Central object** (compulsory: `central_name`, `central_start`, `central_unique`). The thing
one case is about. No flow of a new client can be added or changed, the blank one included, before
all three are answered; one batch may hold the answers and what they become. "None" is an answer to the last. Becomes: the blank flow's name, case label, plural, icon and code
(`update_flow`), the start form (`add_field`, `arrange_form`; keep the blank form's `title` as the
field that names a case and give it their word for it) and `set_unique`.

**2. Associated objects.** Things with a life of their own that belong to it. For each: its own flow
now (`add_flow`, opened from a step with `start_case` or picked with a lookup), master data
(`add_list`), or a later release (`later`). What has no steps of its own is only a field or a
document.

**3. Organisation and people.** Departments, levels (junior first) and who starts a case:
`add_department`, `set_flow_start`. Move the example step and stage to one of them and remove the
example department in the same batch. People are added by the client's admin on People, or proposed
with `propose_people` if you have it: you never create one.

**4. Tasks and what starts them.** One question for each department, then one for each step. When
departments wait for each other's single steps, keep each department one stage, put its steps in
lanes of one `add_parallel` and give each its own trigger (`set_after` with `step`; `{stage, step}`
names the step it waits for, of another stage or its own). For **each step**
settle five things, and name the steps around it when you ask, for example "What happens to B1 if A1
is skipped or rejected?":

| Ask | What a draft can hold today |
|---|---|
| What starts it? | the case's start; the step before it; whole stages, or single steps of them: all of them done, or any one, or at least so many of them (`{any, at_least}` in `set_after`) |
| What if that is skipped or rejected, or its answer isn't good enough? | `if_not_met` of `set_after` (of an `any`: as soon as too few are left): the stage is skipped too, starts anyway, waits until someone starts it, or the case is rejected with a reason and a status. A rule on the answer ("score above 50") is the stage's `run_if`. A draft where that can happen is refused until it is said. A step with no trigger of its own follows the one before it; `set_skip_if` leaves it out by a rule on fields |
| What if that is redone later? | `if_reopened` on that trigger in `set_after`, for work that has started when a repair reopens the step it waited for: it keeps going and its holders are told (the default), pauses until the step is approved again, or restarts then with its earlier answers. For a step's own trigger only the default works, so leave it out there. Who approved the reopened step approves again, unless its chain says `if_reopened: keep` (`set_approval_chain`) |
| What does its own failure do? | an approval's reject rejects the case, closes it, ends the stage or goes back to a step (`on_reject`); a button does the same (`set_outcomes`: `@reject`, `@close`, `@end`, a step); a system's refusal goes to a step (`on_error`) |
| How long may it take? | nothing, or a time (`set_sla`), and what a missed one does: tells people, hands the step over, sends it back, presses a button, ends the stage, rejects or closes the case |

Ask about the steps you already know in the same message as the departments, and save their
`step_…` items with them. `next_steps` lists the steps nobody has answered for yet, with what the
draft does now as the default. Only a task has a trigger of its own, not a wait, a rule step or a
connector's; nor does a step in a sub-flow or a for-each.

**Uploads** belong to the step that asks for them. Before you add any, ask once for each form, in one
table with a suggestion in every row, so that "yes" settles it:

| Upload | Files | Kinds | Each at most | Every version kept |
|---|---|---|---|---|
| Signed LOI | 1 | PDF | 25 MB | yes |
| Site photos | 3 to 10 | JPG, PNG | 10 MB | no |

and once for the client, "About how many cases start in a month?" (`sites_per_month`, the number in
the answer). Save the answer as `files_<form>` with `fields.<key>` of each upload in `refs`: that is
what confirms a size; one added later gets an item of its own, under the id `next_steps` gives.
Then read back what `next_steps` says in `uploads`, with what it `counts`: "About 125 MB for each
site if every file is as big as it may be; with 100 sites a month 12.5 GB a month, 150 GB a year. Each
new version of the LOI adds to that". An upload nobody confirmed stops
Release to client, not trying it.

Fields, forms, documents and buttons of the steps belong to this part. Remove the example stage in
the batch that adds the first real one.

**5. Conditional approvals.** Who approves which step, in which order, from which amount or for
which kind, and what a no does: `set_approval_chain`; several fields together are one rule table.
Ask as well which later stages can't start without the approval ("May Fit-out begin before Legal
approves the agreement?"), and name them in the chain step's `needed_by`. When a release adds an
approval to a step that running sites have already done, they keep working and its approver is asked
for just what they missed; they wait for it only before those stages, and at their very end.

**6. Managerial roles.** Positions that act by name (`add_role`), and who may withdraw, hold, close,
reassign or repair (`set_flow_controls`, `set_flow_policy`).

**7. Deadlines.** Reminders, who takes over and when (`set_sla`), and who else is told
(`set_notifications`). Where the level above takes over, ask who does when the step is with a
department's highest level already (`top_level_to`: a role, a level, the holder's manager), and
whether an approver of a chain has a time of their own (`approval_step`). Who may give a step more
time, and up to how many days, is `set_flow_policy`'s `extend_by`; while a case is on hold, the
hold's `extend_by` in `set_flow_controls`.

**8. Pages.** `add_object_views`, `add_department_page`, Home (its recipe comes with `list_blocks`),
business statuses.

## From the settled brief to Release

Once `session.part` is null, work on `phase`: close its gaps with the tool each names, and call
`next_steps` again, until `phase` is null.

- **Proof** (7): `validate_draft`, `check_publish`, then every script `next_steps` gives, with
  `simulate_case` or `test_rule_table`. Before the scripts, settle each `value_overwrite` with the
  owner: a change of the steps asks for new proof.
- **Rehearse** (8): a person publishes, in the owner console, to the client in rehearsal, and tries
  it with test users. Say what to try: the normal case, and each reject. Fix what they report, and
  prove it again.
- **Release** (9): name what still stops it (`stops: release`): paths not proved, roles nobody
  holds, connections not set up. A person releases it to the client in the console.

You never publish or release, and never pass a check: a person does. Hand over with what was built,
the defaults taken, and every `later` item.
