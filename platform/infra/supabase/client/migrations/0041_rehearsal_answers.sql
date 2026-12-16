-- 0041: rehearsal answers (#364). While the client is a rehearsal (platform.clients.stage), a
-- connector step never reaches the other system: the worker answers in its place, as a platform
-- owner set here per step. `done` (no row: the default) fills sample outputs, `refused` takes the
-- step's `on_error` (an incident without one), `stop` makes an incident for "Do it by hand".
create table app.rehearsal_answers (
  flow_key   text not null,
  step_id    text not null,
  answer     text not null check (answer in ('done', 'refused', 'stop')),
  updated_at timestamptz not null default now(),
  primary key (flow_key, step_id)
);
