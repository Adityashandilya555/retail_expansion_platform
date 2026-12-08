-- 0029: case controls (issue 220): withdraw a case, hold it and resume it. The engine keeps the
-- state (a withdrawn case's `case_status`, a held case's suspended instances); each action is
-- recorded here with who did it and why, for the case's activity (`by_user` null: the system, e.g.
-- a watch rule's hold). Appended only; a case's rows go with it.
create table app.case_controls (
  id      bigint generated always as identity primary key,
  case_id uuid not null references app.cases (id) on delete cascade,
  action  text not null check (action in ('withdraw', 'hold', 'resume')),
  reason  text check (reason is null or length(reason) > 0),
  by_user uuid,
  at      timestamptz not null default now()
);
create index case_controls_case on app.case_controls (case_id, at);
