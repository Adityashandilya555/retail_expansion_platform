-- 0052: close a case, and move one to another flow (#526). Both are case controls (0029), recorded
-- with who did it and why. `by_kind` owner: a platform owner, from the console (`by_user` is then
-- their id in the platform database, as in app.case_repairs).
alter table app.case_controls drop constraint case_controls_action_check;
alter table app.case_controls add constraint case_controls_action_check
  check (action in ('withdraw', 'hold', 'resume', 'close', 'change_flow'));
alter table app.case_controls add column by_kind text not null default 'client'
  check (by_kind in ('client', 'owner'));

-- A case closed with clean-up steps ends with the last of them, which Operaton records as
-- COMPLETED: its fact is `closed` all the same. 0017's function with only `end_state` changed.
create or replace function app.wh_v1_cases(since timestamptz)
returns table (
  case_id         uuid,
  flow_key        text,
  release_version int,
  started_at      timestamptz,
  ended_at        timestamptz,
  end_state       text,          -- completed | closed | null while running
  current_stage   text,          -- the open stages' keys, comma-separated; null once ended
  changed_at      timestamptz
)
language plpgsql stable set search_path = '' as $$
#variable_conflict use_column
begin
  return query
  select * from (
    select
      c.id,
      c.flow_key,
      c.release_version,
      p.start_time_ at time zone 'UTC',
      p.end_time_ at time zone 'UTC',
      case
        when p.state_ = 'COMPLETED' and not exists (
          select 1 from operaton.act_hi_varinst v
          where v.proc_inst_id_ = p.id_ and v.name_ = 'case_status' and v.text_ = 'closed'
        ) then 'completed'
        when p.state_ in ('COMPLETED', 'EXTERNALLY_TERMINATED', 'INTERNALLY_TERMINATED') then 'closed'
      end,
      s.open_stages,
      greatest(p.start_time_, p.end_time_, s.last_at) at time zone 'UTC' as changed
    from app.cases c
    join operaton.act_hi_procinst p on p.id_ = c.process_instance_id
    -- each stage is a called process keyed `<main process key>__<stage key>` (zm_compiler)
    left join lateral (
      select
        string_agg(distinct substr(k.proc_def_key_, length(p.proc_def_key_) + 3), ',')
          filter (where k.end_time_ is null) as open_stages,
        max(greatest(k.start_time_, k.end_time_)) as last_at
      from operaton.act_hi_procinst k
      where k.root_proc_inst_id_ = c.process_instance_id and k.id_ <> c.process_instance_id
    ) s on true
  ) f
  where f.changed > since;
end $$;
