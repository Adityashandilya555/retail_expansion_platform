-- 0085: more time for one open step (#720). One row each time somebody asked for it or gave it. The
-- agreed date replaces the one worked out from the step's SLA; `zm_api.more_time` sets the engine
-- by the open rows, and the worker checks them every pass.

create table app.deadline_extensions (
  id            uuid primary key default gen_random_uuid(),
  case_id       uuid not null references app.cases (id) on delete cascade,
  task_ids      text[] not null check (cardinality(task_ids) > 0),  -- the engine's tasks of the
                                   -- step: several for an approval several people give at once
  task_key      text not null,
  step_name     text not null,
  item          text,              -- inside a for-each, the item it is for
  -- asked: waits for an answer; agreed: given, not yet sure the engine took it before the step's
  -- ending; done; refused; too_late: the step had ended first
  state         text not null check (state in ('asked', 'agreed', 'done', 'refused', 'too_late')),
  first_due     timestamptz not null,  -- before any extension of the step
  old_due       timestamptz not null,  -- before this one
  asked_due     timestamptz not null,  -- what was asked for
  new_due       timestamptz not null,  -- the same, until another date is agreed
  days          int not null check (days > 0),
  skip_days_off boolean not null,
  ending_at     timestamptz,       -- when the step's `on_breach` was to happen as it was asked
  asked_by      uuid not null,
  asked_at      timestamptz not null default now(),
  reason        text not null,
  on_hold       boolean not null,  -- the case was held: the hold's own stakeholders decide
  rung          int not null default 0,  -- of those who decide, in order; past the last: client admins
  rung_at       timestamptz not null default now(),
  answer_by     timestamptz,       -- then it goes to the next rung, once
  raised        boolean not null default false,
  waits         boolean not null default false,  -- the ending waits until `answer_by`
  told          uuid[] not null default '{}',    -- who was asked
  decided_by    uuid,
  decided_at    timestamptz,
  answer        text,
  closed_at     timestamptz,       -- its step has ended
  check ((state in ('asked', 'too_late')) or (decided_by is not null and decided_at is not null))
);
create index deadline_extensions_case on app.deadline_extensions (case_id);
-- what the worker and every list read: those whose step is still open
create index deadline_extensions_open on app.deadline_extensions (case_id)
  where closed_at is null and state in ('asked', 'agreed', 'done');

-- 0058's guard: nothing is written to a case that is being deleted
create trigger skip_deleting before insert or update on app.deadline_extensions
  for each row execute function app.skip_deleting();
