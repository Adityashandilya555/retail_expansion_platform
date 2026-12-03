-- 0018: migration decisions and moving running cases to a newer release (#66, blueprint §11).
-- (0017 is the warehouse relay's, #203.) zm_api gets read + write through 0001's default
-- privileges in schema app.

-- the release a case started on: `release_version` moves when the case is migrated, this never
-- does. A field made required "for new sites only" binds cases started on or after the release
-- that made it required (`required_from_version`), whichever release they run on now.
alter table app.cases add column started_version int;
update app.cases set started_version = release_version where started_version is null;
alter table app.cases alter column started_version set not null;

create function app.cases_started_version() returns trigger language plpgsql as $$
begin
  new.started_version := coalesce(new.started_version, new.release_version);
  return new;
end $$;
create trigger cases_started_version before insert on app.cases
  for each row execute function app.cases_started_version();

-- an owner's decision for the next publish, made in the owner console (never by the agent):
-- kind 'type': a published field's type changes to one that stores values the same way
--   (choice 'keep_values'; detail {from, to}: the change it confirms, so another change needs a
--   new decision);
-- kind 'required': a field the draft makes required binds cases already running too
--   (choice 'running_cases'), or only cases started from the new release ('new_cases', also the
--   default when there is no row).
-- Publish reads them and, once it records a new release, deletes them: the release carries them.
create table app.field_decisions (
  field       text not null,
  kind        text not null check (kind in ('type', 'required')),
  choice      text not null check (choice in ('keep_values', 'new_cases', 'running_cases')),
  detail      jsonb not null default '{}',
  decided_by  uuid,                                 -- platform owner (platform.owners.id)
  decided_at  timestamptz not null default now(),
  primary key (field, kind)
);

-- one owner-confirmed move of running cases from one release to the active one: Operaton runs it
-- as batches (one per process definition pair), and reading its status records the cases that
-- moved (app.cases.release_version) once every batch has finished.
create table app.case_migrations (
  id           uuid primary key default gen_random_uuid(),
  from_version int not null references app.releases (version),
  to_version   int not null references app.releases (version),
  case_ids     uuid[] not null,
  batches      jsonb not null,                      -- [{id, source, target}] Operaton batch ids
  status       text not null default 'running' check (status in ('running', 'done', 'failed')),
  moved        int,                                 -- cases on to_version once finished
  started_by   uuid,                                -- platform owner
  started_at   timestamptz not null default now(),
  finished_at  timestamptz
);
-- one move at a time per client: a second would race the first's instances
create unique index case_migrations_one_running on app.case_migrations ((true))
  where status = 'running';
