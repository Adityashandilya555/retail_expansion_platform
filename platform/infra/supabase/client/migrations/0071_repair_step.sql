-- 0071: a repair reopens one step (issue 550): `step` is the task, `stage` its stage. `effects` is
-- what the repair (of a step or a stage) did to the work that had started on it:
--   {paused: [{stage, after: [the triggers no longer met]}], started: [the stages that run again],
--    steps: [the tasks that come again]}
-- A paused stage's steps can't be submitted until those triggers are met again; that is read from
-- here and from the case's marks in the engine. A repair recorded before has none.
alter table app.case_repairs
  drop constraint case_repairs_action_check,
  add constraint case_repairs_action_check check (action in ('move', 'skip', 'reopen', 'step')),
  add column step text,
  add column effects jsonb not null default '{}',
  add constraint case_repairs_step check ((action = 'step') = (step is not null));
