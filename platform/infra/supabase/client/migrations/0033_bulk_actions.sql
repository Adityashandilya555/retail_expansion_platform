-- 0033: escalate a step by hand, broadcast a step, hold many cases at once (issue 248).
-- The engine holds the work (an escalation's task, a broadcast's step, the suspended instances);
-- these rows say who did it and why, for each case's activity. A bulk hold or resume is one
-- app.case_controls row per case (0029), as a single hold is. Appended only; a case's rows go
-- with it.

-- one row per escalation: the step it was raised on (which stays open) and the task it opened
create table app.case_escalations (
  id              uuid primary key,              -- also the escalation task's `zm_escalation`
  case_id         uuid not null references app.cases (id) on delete cascade,
  stage           text,
  task_def_key    text not null,                 -- the step escalated
  task_id         text not null,                 -- its Operaton task id
  target          jsonb not null,                -- "next_level" | {department, level} | {role}
  target_label    text not null,                 -- e.g. "Legal L3"
  reason          text not null check (length(reason) > 0),
  escalation_task text,                          -- the opened task's Operaton id
  by_user         uuid not null,
  at              timestamptz not null default now()
);
create index case_escalations_case on app.case_escalations (case_id, at);
create index case_escalations_task on app.case_escalations (escalation_task);

-- one row per case a broadcast reached; `by_user` null with `by_kind` owner: from the console
create table app.case_broadcasts (
  id        bigint generated always as identity primary key,
  case_id   uuid not null references app.cases (id) on delete cascade,
  broadcast text not null,                       -- the flow's broadcast key
  label     text not null,
  stage     text not null,
  by_user   uuid,
  by_kind   text not null check (by_kind in ('client', 'owner')),
  at        timestamptz not null default now()
);
create index case_broadcasts_case on app.case_broadcasts (case_id, at);
