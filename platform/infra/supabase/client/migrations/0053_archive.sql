-- 0053: archive a case, and restore it (#555). An archived case leaves every list, queue, search and
-- open count; nothing of it is deleted. `app.cases.archived_at` is the state; who did it and why is
-- a case control (0029), like a close.
alter table app.case_controls drop constraint case_controls_action_check;
alter table app.case_controls add constraint case_controls_action_check
  check (action in ('withdraw', 'hold', 'resume', 'close', 'change_flow', 'archive', 'restore'));

alter table app.cases add column archived_at timestamptz;
-- A case archived while it still ran: whether it was on hold before, and every due date it had
-- ({"held": bool, "tasks": {id: at}, "jobs": {id: at}}). A restore counts from these, so doing it
-- again after half of one failed moves nothing twice. Null for a case that had ended.
alter table app.cases add column archive_state jsonb;
create index cases_archived on app.cases (archived_at desc) where archived_at is not null;

-- When a running case stood still, so that ages, overdue marks and reminders worked out from a
-- step's start leave that time out.
create table app.case_pauses (
  id         bigint generated always as identity primary key,
  case_id    uuid not null references app.cases (id) on delete cascade,
  started_at timestamptz not null,
  ended_at   timestamptz not null,
  check (ended_at >= started_at)
);
create index case_pauses_case on app.case_pauses (case_id);
