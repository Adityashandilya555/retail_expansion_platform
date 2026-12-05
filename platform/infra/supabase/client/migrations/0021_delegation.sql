-- 0021: reassigning, taking, asking a colleague and being away (#232).
-- A reassignment row now also records a take, a release, or a step sent back when its holder left
-- (`kind`), why (`reason`) and whether it went back to its group (`to_group`, with `to_user`
-- null). Appended only; a case's rows go with it.
alter table app.task_reassignments
  add column kind text not null default 'reassign'
    check (kind in ('reassign', 'claim', 'unclaim', 'leave')),
  add column reason text,
  add column to_group text,
  alter column to_user drop not null;

-- Asking a colleague (Operaton `delegate`: the owner keeps the task, the delegate helps) and an
-- away window's cover. The delegate's answers wait in `values` until the owner submits the step.
create table app.task_delegations (
  id               bigint generated always as identity primary key,
  case_id          uuid not null references app.cases (id) on delete cascade,
  operaton_task_id text not null,
  task_def_key     text not null,
  owner            uuid not null,
  delegate         uuid not null,
  by_user          uuid not null,
  kind             text not null check (kind in ('ask', 'away')),
  reason           text,
  values           jsonb,
  resolved_at      timestamptz,
  at               timestamptz not null default now()
);
create index task_delegations_task on app.task_delegations (operaton_task_id, id);
create index task_delegations_case on app.task_delegations (case_id, at);

-- Out of office: while a window is active the worker delegates the person's tasks to `cover`,
-- and role steps reach the cover (read at request time, no role_holders row).
create table app.away (
  id        bigint generated always as identity primary key,
  user_id   uuid not null references app.users (id),
  starts_on date not null,
  ends_on   date not null,
  cover     uuid not null references app.users (id),
  by_user   uuid not null,
  at        timestamptz not null default now(),
  check (ends_on >= starts_on),
  check (cover <> user_id)
);
create index away_user on app.away (user_id, ends_on);
create index away_cover on app.away (cover, ends_on);
