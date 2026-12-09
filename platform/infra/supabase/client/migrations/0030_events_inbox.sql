-- 0030: events from outside (issue 244). Another system tells us about a case by webhook
-- (`POST /hooks/{client}/{event}`); "Mark received" in the app does the same by hand.

-- One secret per event, set by a platform owner in the console, sealed with zm_api.secrets
-- (SECRETS_ENCRYPTION_KEY): `{kind: hmac | bearer, secret}`. The agent never reads this table.
create table app.event_secrets (
  event_key  text primary key,
  sealed     bytea not null,
  updated_by uuid,
  updated_at timestamptz not null default now()
);

-- Every authenticated delivery, once: a second one with the same delivery id is ignored.
-- `matched`: a waiting case took it (its values are the submission); `unmatched`: no such case,
-- or nothing of it waited, kept for review in the console.
create table app.events_inbox (
  id            bigint generated always as identity primary key,
  event_key     text not null,
  delivery_id   text not null,
  case_code     text,
  case_id       uuid references app.cases (id) on delete cascade,
  payload       jsonb not null,
  status        text not null default 'received'
                check (status in ('received', 'matched', 'unmatched')),
  reason        text,
  submission_id uuid references app.submissions (id) on delete set null,
  received_at   timestamptz not null default now(),
  unique (event_key, delivery_id)
);
create index events_inbox_review on app.events_inbox (received_at desc) where status <> 'matched';
