-- 0026: case status and notifications (#231). (0025 is #223's.)
-- A case's business status lives here, not in an engine variable: a label set inside a stage
-- process would stay in that child's scope until the stage ends. The API sets it when a decision
-- commits, the worker for a stage's start and end; an update applies only if it is not older than
-- `status_at`, so a late worker read never overwrites a newer API set.
alter table app.cases
  add column status_key   text,
  add column status_label text,
  add column status_at    timestamptz;

-- The outbox: everything worth telling someone about is one row here, unique by `dedupe`, so the
-- API (inside the commit's transaction) and the worker (from Operaton's history, re-reading an
-- overlap) can both write it any number of times. Operaton task ids aren't foreign keys.
create table app.events (
  id           bigint generated always as identity primary key,
  kind         text not null,
  case_id      uuid not null references app.cases (id) on delete cascade,
  task_id      text,
  task_key     text,
  stage        text,
  actor        uuid,
  payload      jsonb not null default '{}',
  dedupe       text not null unique,
  at           timestamptz not null default now(),
  processed_at timestamptz
);
create index events_unprocessed on app.events (processed_at) where processed_at is null;

-- What the worker made of an event for each recipient and channel: the bell reads `in_app` rows,
-- the mailer sends `email` rows whose `sent_at` is null. One row per (event, user, channel).
create table app.notifications (
  id         bigint generated always as identity primary key,
  event_id   bigint not null references app.events (id) on delete cascade,
  user_id    uuid not null references app.users (id) on delete cascade,
  channel    text not null check (channel in ('email', 'in_app')),
  case_id    uuid not null,
  title      text not null,
  link       text not null,
  read_at    timestamptz,
  sent_at    timestamptz,
  created_at timestamptz not null default now(),
  unique (event_id, user_id, channel)
);
create index notifications_user on app.notifications (user_id, created_at desc);

-- How far the worker has read each source of Operaton history.
create table app.event_cursors (
  source text primary key,
  at     timestamptz not null
);
