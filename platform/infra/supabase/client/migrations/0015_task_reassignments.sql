-- 0015: a step assigned from a `user` field handed to someone else (#186). Operaton's own history
-- would name the service account as the one who changed it, so the case's activity reads who did
-- it from here. Appended only; a case's rows go with it. (0013 is #184's, 0014 #185's.)
create table app.task_reassignments (
  id               bigint generated always as identity primary key,
  case_id          uuid not null references app.cases (id) on delete cascade,
  task_def_key     text not null,
  operaton_task_id text not null,
  field            text not null,       -- the user field the step is assigned from
  from_user        uuid,                -- null if nobody held it
  to_user          uuid not null,
  by_user          uuid not null,
  at               timestamptz not null default now()
);
create index task_reassignments_case on app.task_reassignments (case_id, at);
