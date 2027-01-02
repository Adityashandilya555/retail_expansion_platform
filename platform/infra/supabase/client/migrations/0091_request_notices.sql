-- 0091: the bell's notices about a change request (issue 699). `app.notifications` is about cases and
-- written by the worker from their events; a request is in the control plane and has no case, so the
-- API writes these as it answers one.
create table app.request_notices (
  id         bigint generated always as identity primary key,
  user_id    uuid not null references app.users (id) on delete cascade,
  request_id uuid not null,
  title      text not null,
  created_at timestamptz not null default now(),
  read_at    timestamptz
);
create index on app.request_notices (user_id, id desc);
