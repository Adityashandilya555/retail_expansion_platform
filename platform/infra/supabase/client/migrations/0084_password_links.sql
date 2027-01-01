-- 0084: someone who forgot their password chooses a new one through a one-time link (issue 711). The
-- link is an `app.invites` row of an active person. `made_by` is the client admin or the platform
-- owner (not in app.users) who made it; null: the person asked for it, or it is an invite.
alter table app.invites add column made_by uuid;

-- Each new password chosen through such a link, and whose link it was: People shows the last one.
-- Only ever added to: the API can change nothing but how its email went.
create table app.password_changes (
  id         uuid primary key default gen_random_uuid(),
  user_id    uuid not null references app.users (id) on delete cascade,
  at         timestamptz not null default now(),
  link_by    uuid,                                    -- the link's made_by
  mailed_at  timestamptz,
  send_error text
);
create index on app.password_changes (user_id, at desc);
revoke update, delete on app.password_changes from zm_api;
grant update (mailed_at, send_error) on app.password_changes to zm_api;
