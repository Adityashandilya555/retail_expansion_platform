-- 0022: correcting a submitted value (#260). A correction is a new app.case_values row (the old
-- one stays: the field's history reads both) and one row here saying who corrected it, which
-- field, from what to what, and why. Appended only; a case's rows go with it.
create table app.value_corrections (
  id        bigint generated always as identity primary key,
  case_id   uuid not null references app.cases (id) on delete cascade,
  field     text not null,
  old       jsonb,
  new       jsonb,
  reason    text not null check (length(reason) > 0),
  by_user   uuid not null,
  by_kind   text not null check (by_kind in ('client', 'owner')),
  at        timestamptz not null default now()
);
create index value_corrections_case on app.value_corrections (case_id, at);

-- the values a correction wrote (the field, and each computed field that reads it)
alter table app.case_values add column correction_id bigint references app.value_corrections (id);
