-- 0019: repairing a case (#243): move it to a stage, skip a stage, reopen a closed case.
-- A reopen restarts the main process, so the case's earlier instances are kept here (the current
-- one stays in app.cases.process_instance_id) and its history reads across all of them. Every
-- repair is recorded with who did it and why: the case's activity reads it from here, as Operaton
-- would name the service account. Appended only; a case's rows go with it.
create table app.case_instances (
  id          bigint generated always as identity primary key,
  case_id     uuid not null references app.cases (id) on delete cascade,
  instance_id text not null unique,     -- a previous main process instance of the case
  ended_at    timestamptz not null default now()
);
create index case_instances_case on app.case_instances (case_id, id);

create table app.case_repairs (
  id        bigint generated always as identity primary key,
  case_id   uuid not null references app.cases (id) on delete cascade,
  action    text not null check (action in ('move', 'skip', 'reopen')),
  stage     text not null,
  reason    text not null check (length(reason) > 0),
  by_user   uuid not null,
  by_kind   text not null check (by_kind in ('client', 'owner')),
  cancelled jsonb not null default '[]',  -- [{activity_instance_id, stage, task_ids: [..]}]
  at        timestamptz not null default now()
);
create index case_repairs_case on app.case_repairs (case_id, at);
