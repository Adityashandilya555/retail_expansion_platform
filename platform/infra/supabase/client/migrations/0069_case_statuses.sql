-- 0069: a status per department (issue 465). Every status a case was given, when, and by whose work:
-- the department of the step or stage that set it, or null for the case's main status (the one
-- `app.cases.status_key` shows now). A department's status, and any status at an earlier time (a
-- KPI's), is the last row up to then.
create table app.case_statuses (
  id         bigint generated always as identity primary key,
  case_id    uuid not null references app.cases (id) on delete cascade,
  department text,
  key        text not null,
  label      text not null,
  at         timestamptz not null
);
create index case_statuses_case on app.case_statuses (case_id, department, at desc, id desc);

insert into app.case_statuses (case_id, key, label, at)
select id, status_key, coalesce(status_label, status_key), coalesce(status_at, now())
from app.cases where status_key is not null;

-- 0058's guard: nothing is written to a case that is being deleted
create trigger skip_deleting before insert or update on app.case_statuses
  for each row execute function app.skip_deleting();
