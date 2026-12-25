-- 0061: a hold may pause the case's deadlines (issue 521). Both columns are a `hold` row's.
-- `clock`: the flow's `controls.hold.clock` when the case was held, so a release that changes it
-- meanwhile doesn't change this hold. Null, a hold from before this, reads as `pause`.
-- `dues`: the due dates the resume moves, as they were, by Operaton job or task id. Written once,
-- before the first is moved: a resume that is tried again counts from these, never from dates it
-- already moved.
alter table app.case_controls
  add column clock text check (clock in ('pause', 'keep_running')),
  add column dues jsonb;
