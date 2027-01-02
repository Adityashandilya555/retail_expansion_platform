-- 0081: missing approvals (#844). A move puts a case at its current position on the new release and
-- never replays what came before it, so an approval the release added to a step the case finished
-- is asked for apart from the steps: one request per (case, approval step), written when the move
-- is recorded. While one holds the case it waits before the stages that need the approval, and
-- before its end.

-- the release's processes have those waiting points; false: published before they existed
alter table app.releases add column waits boolean not null default false;

-- when the worker last checked that a moved case didn't finish without an approval it needs
alter table app.cases add column approvals_checked_at timestamptz;

create table app.missing_approvals (
  id              uuid primary key default gen_random_uuid(),
  case_id         uuid not null references app.cases (id) on delete cascade,
  flow            text not null,
  task            text not null,                    -- the step approved
  step            text not null,                    -- its approval step, as `release_version` names it
  from_version    int not null references app.releases (version),  -- the release without it
  release_version int not null references app.releases (version),
  why             text not null,                    -- "finished Agreement check before …"
  -- these hold the case: paused (the flow comes to the step again), to_choose (a client admin says
  -- who), open (asked), refused; watching doesn't: whether it is needed can't be told yet
  status          text not null check (status in ('paused', 'to_choose', 'open', 'refused',
                  'watching', 'approved', 'waived', 'not_needed')),
  -- each time the step was done without it: [{submission, item, need, sure}]; one but for a
  -- step done for each item of a list
  runs            jsonb not null default '[]',
  -- whom it is asked of: [{department, level, region?} | {role} | {user}], a level as
  -- `release_version` numbers it, or the release `on` of one a client admin chose
  asked           jsonb not null default '[]',
  chosen          boolean not null default false,   -- a client admin said whom, not the release
  log             jsonb not null default '[]',      -- [{status, at, by?, text?}], oldest first
  opened_at       timestamptz not null default now(),
  checked_at      timestamptz not null default now(),
  closed_at       timestamptz,
  check ((status in ('approved', 'waived', 'not_needed')) = (closed_at is not null))
);
create unique index missing_approvals_one_live on app.missing_approvals (case_id, step)
  where closed_at is null;
create index missing_approvals_case on app.missing_approvals (case_id);

-- 0058's guard: nothing is written to a case that is being deleted
create trigger skip_deleting before insert or update on app.missing_approvals
  for each row execute function app.skip_deleting();
