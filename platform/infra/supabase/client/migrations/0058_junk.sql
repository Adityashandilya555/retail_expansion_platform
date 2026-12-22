-- 0058: Junk, and deleting a case for good (#556). (0054 to 0057 are taken by open work.)
-- An archived case can be moved to Junk (`junked_at`, still archived, so it stays out of every list)
-- and from there deleted for good with all its data. Who did what is a case control, like an archive.
alter table app.case_controls drop constraint case_controls_action_check;
alter table app.case_controls add constraint case_controls_action_check
  check (action in ('withdraw', 'hold', 'resume', 'close', 'change_flow', 'archive', 'restore',
                    'junk', 'unjunk'));

alter table app.cases add column junked_at timestamptz;
-- Set once, before anything of the case is removed: from then on nothing opens, restores or changes
-- it, and the worker goes on until the row itself is gone.
alter table app.cases add column deleting_at timestamptz;
alter table app.cases add constraint cases_junked_archived
  check (junked_at is null or archived_at is not null);
alter table app.cases add constraint cases_deleting_junked
  check (deleting_at is null or junked_at is not null);
create index cases_junked on app.cases (junked_at desc) where junked_at is not null;

-- One deletion from the request to its one log line. `asked`: a second person has to agree;
-- `deleting`: the worker's job, tried again until it is done. `done`: the case is gone and only the
-- code, the flow, who, when and why are left (the check keeps it so).
create table app.case_deletions (
  id        uuid primary key default gen_random_uuid(),
  case_id   uuid unique references app.cases (id) on delete cascade,
  code      text not null,
  flow_key  text not null,
  reason    text not null check (length(reason) between 1 and 1000),
  by_user   uuid,                                 -- null: by itself, after its days in Junk
  agreed_by uuid,
  at        timestamptz not null default now(),   -- asked, then started, then done
  state     text not null default 'asked' check (state in ('asked', 'deleting', 'done')),
  instances text[],                               -- its engine instances, kept until all are gone
  error     text,                                 -- why the last try stopped
  check (agreed_by is distinct from by_user or by_user is null),
  check ((state = 'done') = (case_id is null)),
  check (state <> 'done' or (instances is null and error is null))
);
create index case_deletions_at on app.case_deletions (at desc);

-- What reports keep of deleted cases: how many completed a stage in a quarter of an hour, which is
-- in the same day, week and month as the completion was in every time zone. No case, no value.
create table app.deleted_counts (
  flow_key text not null,
  stage    text not null,
  at       timestamptz not null,
  n        int not null,
  primary key (flow_key, stage, at)
);

-- A stage that waits for a case that is deleted still has to be told it is over (0025's outbox), so
-- the link outlives the child until then.
alter table app.case_links alter column child_case_id drop not null;
alter table app.case_links drop constraint case_links_child_case_id_fkey;
alter table app.case_links add constraint case_links_child_case_id_fkey
  foreign key (child_case_id) references app.cases (id) on delete set null;

-- Nothing is written to a case that is being deleted, whichever path forgets to ask: the row is
-- skipped, not refused, so a worker's pass over many cases doesn't fail for one. What a foreign key
-- does by itself (depth 2) goes through: that is the deletion.
create function app.skip_deleting() returns trigger language plpgsql set search_path = '' as $$
begin
  if pg_trigger_depth() = 1 and exists (
    select 1 from app.cases c where c.id = new.case_id and c.deleting_at is not null
  ) then
    return null;
  end if;
  return new;
end $$;
create function app.skip_deleting_case() returns trigger language plpgsql set search_path = '' as $$
begin
  if pg_trigger_depth() = 1 and old.deleting_at is not null then
    return null;
  end if;
  return new;
end $$;
create trigger skip_deleting before update on app.cases
  for each row execute function app.skip_deleting_case();
do $$
declare t text;
begin
  for t in
    select c.table_name from information_schema.columns c
    join information_schema.tables b using (table_schema, table_name)
    where c.table_schema = 'app' and c.column_name = 'case_id' and b.table_type = 'BASE TABLE'
      and c.table_name <> 'case_deletions'
  loop
    execute format('create trigger skip_deleting before insert or update on app.%I'
      ' for each row execute function app.skip_deleting()', t);
  end loop;
end $$;
