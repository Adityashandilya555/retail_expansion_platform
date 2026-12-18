-- 0046: missing details (#424). A move puts a case at its current position on the new release and
-- never replays what came before it, so a field the new release requires of running sites that only
-- a step the case will never meet places is asked apart from the steps: one request per (case,
-- placing step), opened when the move is recorded, filled by that step's people (or `assignee`, once
-- the client admin gave it to someone), or waived by the client admin with a reason.
create table app.missing_details (
  id              uuid primary key default gen_random_uuid(),
  case_id         uuid not null references app.cases (id) on delete cascade,
  flow            text not null,
  step            text not null,                    -- a task id, or `start` for the start form
  fields          text[] not null check (cardinality(fields) > 0),
  release_version int not null references app.releases (version),
  status          text not null default 'open' check (status in ('open', 'done', 'waived')),
  assignee        uuid references app.users (id),
  reason          text check (length(reason) <= 500),
  created_at      timestamptz not null default now(),
  done_at         timestamptz,
  done_by         uuid references app.users (id),
  check ((status = 'open') = (done_at is null)),
  check (status <> 'waived' or reason is not null)
);
create unique index missing_details_one_open on app.missing_details (case_id, step)
  where status = 'open';
alter table app.case_values add column missing_details_id uuid references app.missing_details (id);
