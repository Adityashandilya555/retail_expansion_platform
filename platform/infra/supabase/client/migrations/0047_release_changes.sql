-- 0047: release changes (issue 434). One decision moves the running sites of older releases to the
-- active one: which sites (`codes`, null: all), and per changed rule (`changed`, keyed
-- "{kind}:{stage}:{rule}") whether its sites stay (`leave`), move keeping what was decided
-- (`keep`) or move and redo the stage (`reopen`, owners only); an owner may also choose per site
-- (`sites`). The worker carries it out pass after pass (`zm_api.release_change.carry_out`) until
-- no site in scope would move later. The owner and the client admin see and edit the same one.
create table app.release_changes (
  id            uuid primary key default gen_random_uuid(),
  -- cascade: a release is never deleted in use; the test stacks clear theirs
  to_version    int not null references app.releases (version) on delete cascade,
  codes         text[],
  changed       jsonb not null default '{}',   -- rule group -> {choice, by, as, at}
  sites         jsonb not null default '{}',   -- owner only: code -> {choice, by, at}
  started_by    uuid,                          -- null: opened by a publish with "Move running sites"
  started_as    text check (started_as in ('owner', 'admin')),
  status        text not null default 'open'
                check (status in ('open', 'done', 'stopped', 'superseded')),
  next_check_at timestamptz not null default now(),
  -- what the worker's last pass found: outcome -> number of sites (the client app's progress)
  counts        jsonb not null default '{}',
  checked_at    timestamptz,
  created_at    timestamptz not null default now(),
  closed_at     timestamptz,
  check ((status = 'open') = (closed_at is null))
);
create unique index release_changes_one_open on app.release_changes ((true)) where status = 'open';

alter table app.case_migrations
  add column change_id uuid references app.release_changes (id) on delete set null;
create index case_migrations_change on app.case_migrations (change_id) where change_id is not null;

-- a release published with "Move running sites" before this migration keeps moving its sites:
-- `auto_move` cleared the flag once it was done, so a set flag on the active release is unfinished
insert into app.release_changes (to_version)
select version from app.releases where active and move_running;
