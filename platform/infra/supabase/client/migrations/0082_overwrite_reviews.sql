-- 0082: an answer one person replaced although another saved it while both had a step open, and a
-- rule reads it (issue 644): what it was, what it is, and why. A client admin, or whoever may
-- correct the field, accepts it; a correction of the field or the end of the case closes it too,
-- which is read from those. (0078 to 0081 are in open pull requests.)
create table app.overwrite_reviews (
  id            bigint generated always as identity primary key,
  case_id       uuid not null references app.cases (id) on delete cascade,
  submission_id uuid not null references app.submissions (id) on delete cascade,
  field         text not null,
  had           jsonb not null,
  had_by        uuid not null,
  value         jsonb not null,
  reason        text not null check (length(reason) > 0),
  at            timestamptz not null default now(),
  accepted_by   uuid,
  accepted_at   timestamptz,
  unique (submission_id, field)
);
create index overwrite_reviews_open on app.overwrite_reviews (case_id) where accepted_at is null;
-- 0058's guard: nothing is written to a case that is being deleted
create trigger skip_deleting before insert or update on app.overwrite_reviews
  for each row execute function app.skip_deleting();
