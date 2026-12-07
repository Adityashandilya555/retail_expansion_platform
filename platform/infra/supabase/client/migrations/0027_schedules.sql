-- 0027: date-driven and recurring cases (issue 246): the worker starts cases by itself, as the
-- system user, from a date rule (a case's date field falls due) or a flow's schedule (every period).
-- The system user is a real, active user row (the task code needs one) that nobody can sign in as
-- (no password), has no memberships and isn't mirrored to Operaton; one per client at most.
alter table app.users add column is_system boolean not null default false;
create unique index users_one_system on app.users ((true)) where is_system;
insert into app.users (email, name, status, password_hash, is_system)
values ('system@zm.invalid', 'Automatic', 'active', null, true)
on conflict do nothing;

-- One row per date rule firing: the due date is part of the key, so a date moved by a correction
-- is a new due date and may start another case. A case's rows go with it.
create table app.date_rule_runs (
  id              bigint generated always as identity primary key,
  rule            text not null,
  source_case_id  uuid not null references app.cases (id) on delete cascade,
  due_date        date not null,
  started_case_id uuid references app.cases (id) on delete set null,
  at              timestamptz not null default now(),
  unique (rule, source_case_id, due_date)
);
create index date_rule_runs_started on app.date_rule_runs (started_case_id);
create index date_rule_runs_source on app.date_rule_runs (source_case_id);

-- One row per scheduled case: a cycle runs once per flow (and per source case with `for_each`).
create table app.schedule_runs (
  id              bigint generated always as identity primary key,
  flow            text not null,
  cycle_start     date not null,
  source_case_id  uuid references app.cases (id) on delete cascade,
  started_case_id uuid references app.cases (id) on delete set null,
  at              timestamptz not null default now()
);
create unique index schedule_runs_once on app.schedule_runs
  (flow, cycle_start, coalesce(source_case_id, '00000000-0000-0000-0000-000000000000'::uuid));
create index schedule_runs_started on app.schedule_runs (started_case_id);
create index schedule_runs_source on app.schedule_runs (source_case_id);
