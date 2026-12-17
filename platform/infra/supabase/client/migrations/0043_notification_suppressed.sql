-- 0043: the rehearsal outbox (issue 361). While the client is a rehearsal (platform.clients.stage)
-- its people may have made-up addresses: the mailer settles a due mail without sending it and
-- stamps it here (unless the person switched email off), and the owner console lists those rows as
-- what would have gone.
alter table app.notifications add column suppressed_at timestamptz;
create index notifications_suppressed on app.notifications (suppressed_at desc)
  where suppressed_at is not null;
