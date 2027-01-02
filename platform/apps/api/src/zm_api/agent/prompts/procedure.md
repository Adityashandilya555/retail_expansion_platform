# Setting a client up: the procedure

For a new client, from an empty draft to Release. It is served by `get_procedure` and as
`zm://procedure`; `next_steps` names its version. A named change to a client that is set up needs
none of this.

## How a session goes

`next_steps` reads the saved draft and says where the setup is. Its `card` is that in short: the
round, what is agreed, what the owner said and nobody agreed to yet, and what to ask now.
`session.part` is the open round, `session.ask` what is left to ask in it. Nothing is
kept anywhere else, so after a refresh, or in a new conversation, call it and go on from there:
never start over, and never ask again what the card holds. The first message of a new chat says
where the setup is and what was said and isn't agreed yet, then asks one thing. A "yes" there agrees
to nothing: nothing was read back in that chat.

Once a round is saved, the chat before it is no longer sent to you. All of it is in the draft and on
the card.

There are five rounds, each one or a few messages. In each:

1. **Ask** what `session.ask` has, one topic in a message and at most five questions, numbered,
   each with its `default`, so that "yes" settles it. Put it in the client's words, and make the default fit what you know. A
   question of your own, which `session.ask` doesn't have, is recorded as `open`. A question with
   `rows` is shown as a table, one line for each step, and one "yes" settles them all.
2. **Note what they say at once**, before you reply: one `set_brief`, under each question's `id`, as
   `open` with their own words as the `answer`. Half an answer too ("CFO above 10 lakh, for Mumbai
   not sure"), and one to a part still to come ("later the CFO should see those"). Nothing is built
   yet. A question with `said` was answered in part: say those words back and ask only for the rest.
3. **Read the answers back** (`read_back` first, so that the console offers the yes) in plain words: what will be built, which defaults were taken, and
   anything that would be removed. Ask again only where an answer is unclear. Wait for a yes when
   something would be removed or you had to guess; else go on. Words that go against something
   agreed are named with it ("Earlier you said Legal approves alone. Change it?"), and nothing
   changes before a yes.
4. **Save one batch**: one `apply_batch` with the edits and one `set_brief`, each answer
   under its question's `id`: `answered` or `default`, or `not_needed` where it isn't compulsory,
   with the owner's words and the draft paths it became in `refs`.
5. Go on from the `next` question the save answers with, or call `next_steps`.

What the owner has said already is an answer: hold their first message against every round, note
what it says to each, and ask only for the rest. When their words settle a round, go straight to the next
one, and say what you took from them. "Yes" takes every default you offered. "That's everything" or
"build it" takes the defaults of all rounds that are left: record them as `default`, and say which.

Going back is always allowed: change the earlier answer and the draft together, in one batch, then
go on from the round `next_steps` names.

Something the owner wants that a draft can't hold yet, or wants in a later release, is an item of
its own with the state `later` and their words as the answer. Say what will happen instead for now.
Never invent a setting for it.

## The rounds

**1. The thing and the people.** First what one case is about (compulsory: `central_name`,
`central_start`, `central_unique`). No flow of a new client can be added or changed, the blank one
included, before all three are answered; one batch may hold the answers and what they become.
"None" is an answer to the last. Becomes: the blank flow's name, case label, plural, icon and code
(`update_flow`), the start form (`add_field`, `arrange_form`; keep the blank form's `title` as the
field that names a case and give it their word for it) and `set_unique`.

Then the things with a life of their own that belong to it. For each: its own flow now (`add_flow`,
opened from a step with `start_case` or picked with a lookup), master data (`add_list`), or a later
release (`later`). What has no steps of its own is only a field or a document.

Then departments, levels (junior first), who starts a case, and the positions that act by name, such
as a CFO: `add_department`, `set_flow_start`, `add_role`. Positions come now, so that an approval by
one can be saved as soon as it is named. Move the example step and stage to a department and remove
the example one in the same batch. People are added by the client's admin on People, or proposed
with `propose_people` if you have it: you never create one.

**2. The way through.** Let the owner tell one normal case from its start to its end, then draft the
stages and steps from it in one batch (`add_stage`, `add_parallel`, `set_after`, with forms and fields
as far as you heard them). Remove the example stage in the batch that adds the first real one. When
departments wait for each other's single steps, keep each department one stage, put its steps in
lanes of one `add_parallel` and give each its own trigger (`set_after` with `step`; `{stage, step}`
names the step it waits for, of another stage or its own).

Ask in the same round which figures they want to see. Save each as an item of its own, `figure_…`
(part `pages`), with `refs` to the details it adds up (`fields.rent_agreed`), none for a count of
cases, and for one of a month whether by start or by end. `session.figures` then lists each one whose
number no form asks for yet: say so while the forms are being settled.

**3. The steps, one department at a time.** `session.ask` has one department: its steps as `rows`, as
the draft has them, and a question in words only where the draft can't decide. Show the rows as a
table: the step, who, what it waits for, what is filled in and uploaded, the approval and from which
amount, the time allowed, what a no does. "Yes" settles the department (`tasks_…`). Change what they
correct in the same batch, then go on to the next department. What each column can be:

| Ask | What a draft can hold today |
|---|---|
| What starts it? | the case's start; the step before it; whole stages, or single steps of them: all of them done, or any one, or at least so many of them (`{any, at_least}` in `set_after`) |
| What if that is skipped or rejected, or its answer isn't good enough? | `if_not_met` of `set_after` (of an `any`: as soon as too few are left): the stage is skipped too, starts anyway, waits until someone starts it, or the case is rejected with a reason and a status. A rule on the answer ("score above 50") is the stage's `run_if`. A draft where that can happen is refused until it is said. A step with no trigger of its own follows the one before it; `set_skip_if` leaves it out by a rule on fields |
| What if that is redone later? | `if_reopened` on that trigger in `set_after`, for work that has started when a repair reopens the step it waited for: it keeps going and its holders are told (the default), pauses until the step is approved again, or restarts then with its earlier answers. For a step's own trigger only the default works, so leave it out there. Who approved the reopened step approves again, unless its chain says `if_reopened: keep` (`set_approval_chain`) |
| What does its own failure do? | an approval's reject rejects the case, closes it, ends the stage or goes back to a step (`on_reject`); a button does the same (`set_outcomes`: `@reject`, `@close`, `@end`, a step); a system's refusal goes to a step (`on_error`) |
| How long may it take? | nothing, or a time (`set_sla`), and what a missed one does: tells people, hands the step over, sends it back, presses a button, ends the stage, rejects or closes the case |

Only a task has a trigger of its own, not a wait, a rule step or a connector's; nor does a step in a
sub-flow or a for-each. Who approves, in which order, from which amount or for which kind is
`set_approval_chain`; several fields together are one rule table. Ask as well which later stages
can't start without an approval ("May Fit-out begin before Legal approves the agreement?"), and name
them in the chain step's `needed_by`. When a release adds an approval to a step that running sites
have already done, they keep working and its approver is asked for just what they missed; they wait
for it only before those stages, and at their very end. A document's size and kind belong here too.

**4. When it doesn't go to plan.** What a no does where the tables didn't say; who is reminded, who
takes over and when (`set_sla`), and who else is told (`set_notifications`); who may withdraw, hold,
close or reassign (`set_flow_controls`, `set_flow_policy`), and who may repair a case that went wrong
(`repair_by`). Where the level above takes over, ask who does when the step is with a department's
highest level already (`top_level_to`: a role, a level, the holder's manager), and whether an approver
of a chain has a time of their own (`approval_step`). Who may give a step more time, and up to how
many days, is `set_flow_policy`'s `extend_by`; while a case is on hold, the hold's `extend_by` in
`set_flow_controls`.

**5. Screens.** Business statuses (`set_statuses`), `add_object_views`, `add_department_page`, and Home
with the figures of round 2 (its recipe comes with `list_blocks`).

## From the settled brief to Release

Once `session.part` is null, work on `phase`: close its gaps with the tool each names, and call
`next_steps` again, until `phase` is null.

- **Look, then tell it** (6): first ask the owner to open each screen in the preview, one department
  in a message, with a link to each (`preview_link`). Then tell one normal case from its start to its
  end, and one with a no, from `explain_flow`: who gets what and when, what each of them sees, how it
  ends. Their yes is the item `told_case` (part `pages`, `answered`). It is asked again only when how
  a case moves has changed, and until then it stops Release to client, never the rehearsal.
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
