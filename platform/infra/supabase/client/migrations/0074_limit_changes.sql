-- 0074: the limits a client admin changes with no publish (issue 494), as the log of their changes. The
-- last row of a limit is in force; `new` null: the published value again. Never edited. `old` is what
-- was in force before it, so the history reads right after a later publish.
create table app.limit_changes (
  id         bigint generated always as identity primary key,
  key        text not null,
  old        numeric not null,
  new        numeric,
  reason     text,
  changed_by uuid not null references app.users (id),
  at         timestamptz not null default now()
);
create index limit_changes_key on app.limit_changes (key, id desc);
