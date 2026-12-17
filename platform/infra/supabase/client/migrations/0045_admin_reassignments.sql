-- 0045: steps no one can take (#423). The client admin (or the owner, from the console) gives
-- such a step to a person or offers it to a team: a reassignment row of kind `admin`, and who did
-- it (`by_kind`: an owner isn't one of the client's users, so the activity can't name them).
alter table app.task_reassignments drop constraint task_reassignments_kind_check;
alter table app.task_reassignments add constraint task_reassignments_kind_check
  check (kind in ('reassign', 'claim', 'unclaim', 'leave', 'admin'));
alter table app.task_reassignments
  add column by_kind text not null default 'client' check (by_kind in ('client', 'owner'));
