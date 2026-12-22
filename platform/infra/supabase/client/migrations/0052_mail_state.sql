-- 0052: why mail isn't going out (#472). Only the worker knows its mail settings, so it writes here
-- which are missing ([] = email is set up); the API reads it for the owner console and for whoever
-- invites a person. Each mail the service refused keeps the last reason; with a setting missing,
-- that is the reason for all of them. (0049-0051 are open PRs'.)
create table app.mail_state (
  id      smallint primary key default 1 check (id = 1),
  missing text[] not null
);
alter table app.invites add column send_error text;
alter table app.notifications add column send_error text;
