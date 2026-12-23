-- 0064: the saved answers of an open step (#478). One row per engine task, whoever holds it: taking,
-- releasing, reassigning, asking a colleague or a hold never touches it. Nothing here is a case
-- value: rules, KPIs and `case_values` read a step's answers only once they are submitted.
create table app.step_drafts (
  operaton_task_id text primary key,
  case_id          uuid not null references app.cases (id) on delete cascade,
  task_def_key     text not null,
  version          int not null default 1,        -- the next save must name it, else 409
  values           jsonb not null default '{}',   -- field -> value; null: cleared by hand
  saved            jsonb not null default '{}',   -- field -> {by, at}: who saved it last, and when
  files            text[] not null default '{}',  -- the storage keys `values` names, checked on save
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  updated_by       uuid not null,
  ended_at         timestamptz                    -- submitted, or the step ended without a submit
);
create index step_drafts_step on app.step_drafts (case_id, task_def_key, updated_at);
create index step_drafts_open on app.step_drafts (updated_at) where ended_at is null;
-- 0058's guard: nothing is written to a case that is being deleted
create trigger skip_deleting before insert or update on app.step_drafts
  for each row execute function app.skip_deleting();
