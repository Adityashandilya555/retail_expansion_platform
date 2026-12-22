-- 0054: the build phases' checks (#539). (0052 and 0053 are taken by open work.)
-- What the client's owner set a check to, in place of its default (`zm_schema.coverage.RULES`).
-- Kept out of the draft, which the agent edits: only a person in the owner console changes it.
create table app.check_settings (
  rule       text primary key,
  mode       text not null check (mode in ('stop', 'warn')),
  set_by     uuid,                                  -- platform owner (platform.owners.id)
  set_at     timestamptz not null default now()
);

-- A problem a person let through, with why. `problem` names exactly what they saw
-- (`zm_schema.coverage.Gap.id`): a new or different one asks again. It goes once Publish no longer
-- finds the problem. Who, when and why stay on each release (platform.releases.checks_passed).
create table app.check_passes (
  problem     text primary key,
  rule        text not null,
  reason      text not null check (length(reason) between 1 and 500),
  passed_by   uuid,                                 -- platform owner; null: the command line
  passed_name text not null,
  passed_at   timestamptz not null default now()
);

-- the release a run proved, by its digest (`app.releases.sha256`): Release to client checks the
-- published release, whose paths may have been proved on a draft that has moved on since
alter table app.draft_checks add column release_sha256 text;
create index draft_checks_release on app.draft_checks (release_sha256);
