-- 0059: the case fact says how the case ended (issue 552): `rejected`, `closed` or `completed`. A
-- case that rejects, closes or withdraws ends at an end event, which Operaton records as COMPLETED,
-- so 0017 read all of them as `completed`; the main process's `case_status` says which. A withdrawn
-- case reads `closed`, as one ended from outside does, and so does one a person closed (a bare
-- `closed`, 0052). Rows already copied to the platform change
-- only when their case does. Same name, columns and grants as 0017.
create or replace function app.wh_v1_cases(since timestamptz)
returns table (
  case_id         uuid,
  flow_key        text,
  release_version int,
  started_at      timestamptz,
  ended_at        timestamptz,
  end_state       text,          -- completed | rejected | closed | null while running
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
        when p.end_time_ is null then null
        when cs.v like 'rejected:%' then 'rejected'
        when cs.v like 'closed:%' or cs.v in ('closed', 'withdrawn') then 'closed'
        when p.state_ = 'COMPLETED' then 'completed'
        when p.state_ in ('EXTERNALLY_TERMINATED', 'INTERNALLY_TERMINATED') then 'closed'
      end,
      s.open_stages,
      greatest(p.start_time_, p.end_time_, s.last_at) at time zone 'UTC' as changed
    from app.cases c
    join operaton.act_hi_procinst p on p.id_ = c.process_instance_id
    -- the main process's own `case_status`, as the cases list reads it (zm_api.lookups)
    left join lateral (
      select v.text_ as v
      from operaton.act_hi_varinst v
      where v.proc_inst_id_ = p.id_ and v.name_ = 'case_status'
      order by (v.execution_id_ = v.proc_inst_id_) desc, v.create_time_ desc
      limit 1
    ) cs on true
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
