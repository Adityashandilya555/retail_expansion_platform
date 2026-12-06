-- 0025: linked cases (#223): a step of one case opens a case of another flow, and can wait for it.
-- The worker records the link when it starts the child; `external_task_id` is unique, so a
-- re-fetched step (an expired lock after a crash) finds its child instead of starting another.
-- With `wait` the worker polls the child's status into `result`, and `notified_at` says the
-- parent's stage has been told (a message the engine refuses stays null: the table is the
-- outbox). A case's rows go with it.
create table app.case_links (
  id                bigint generated always as identity primary key,
  parent_case_id    uuid not null references app.cases (id) on delete cascade,
  child_case_id     uuid not null references app.cases (id) on delete cascade,
  step              text not null,                -- the parent's step id
  parent_instance_id text not null,               -- the stage process instance holding the step
  external_task_id  text not null unique,
  wait              boolean not null,
  result            text check (result in ('completed', 'rejected', 'withdrawn')),
  notified_at       timestamptz,
  created_at        timestamptz not null default now()
);
create index case_links_child on app.case_links (child_case_id);
create index case_links_parent on app.case_links (parent_case_id);
