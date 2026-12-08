-- 0028: stage runs as facts (S3-41): one row per run of a stage in a case, for KPIs. `wh_v1_*`
-- (0017) has case and task times but no stage start and end, and v1 is a frozen contract, so this
-- is a new versioned function next to it, with 0017's rules: a function (Operaton makes its
-- tables after the vault is migrated), only ids, keys, times and states (no names, field values,
-- free text or file keys), and `since` returns the rows changed after it.
--
-- A run is a stage's call activity `call_<stage>` (zm_compiler: one called process per stage,
-- the flow's own stages in its main process, a sub-flow's in the sub-flow's process, and a
-- sub-flow use's own `call_<use>`), or the gateway `skip_<stage>` a stage passes through when its
-- `run_if` doesn't hold (#216). They are read across the case's main instances (a reopen starts
-- a new one, 0020), so a stage moved back to (or reopened) has a second run. Parallel stages
-- overlap: each has its own times.
--
-- end_state: `completed`; `rejected` (an approval ended only the stage: its process set
-- `<stage>_result` to `rejected`, #216); `skipped` (its run_if didn't hold, or a repair skipped
-- it); `moved` (a repair moved the case elsewhere while it ran); `closed` (the case was closed in
-- it, or the close cut it short); null while it runs.
-- shortcut: Operaton's `timestamp` read as UTC, as 0017.

create function app.wh_v2_stages(since timestamptz)
returns table (
  case_id         uuid,
  flow_key        text,
  release_version int,
  stage           text,          -- the stage's key, or a sub-flow use's
  run             int,           -- 1 for the stage's first run in the case, then 2, ...
  started_at      timestamptz,
  ended_at        timestamptz,
  end_state       text,          -- completed | rejected | skipped | moved | closed | null
  changed_at      timestamptz
)
language plpgsql stable set search_path = '' as $$
#variable_conflict use_column
begin
  return query
  select * from (
    select
      r.case_id,
      r.flow_key,
      r.release_version,
      r.stage,
      (row_number() over (partition by r.case_id, r.stage order by r.started_at, r.id))::int,
      r.started_at,
      r.ended_at,
      r.end_state,
      greatest(r.started_at, r.ended_at) as changed
    from (
      select
        c.id as case_id,
        c.flow_key,
        c.release_version,
        a.id_ as id,
        substr(a.act_id_, 6)::text as stage,  -- after `call_` or `skip_`
        a.start_time_ at time zone 'UTC' as started_at,
        case
          when a.act_type_ = 'exclusiveGateway' then a.start_time_ at time zone 'UTC'
          else a.end_time_ at time zone 'UTC'
        end as ended_at,
        case
          when a.act_type_ = 'exclusiveGateway' then 'skipped'
          when a.end_time_ is null then null
          when a.act_inst_state_ = 2 then coalesce(
            (
              select case x.action when 'skip' then 'skipped' when 'move' then 'moved'
                else 'closed' end
              from app.case_repairs x, jsonb_array_elements(x.cancelled) e
              where x.case_id = c.id and e ->> 'activity_instance_id' = a.id_
              limit 1
            ),
            'closed'
          )
          when exists (
            select 1 from operaton.act_hi_varinst v
            where v.proc_inst_id_ = a.call_proc_inst_id_
              and v.name_ = substr(a.act_id_, 6) || '_result' and v.text_ = 'rejected'
          ) then 'rejected'
          else 'completed'
        end as end_state
      from app.cases c
      cross join lateral (
        select c.process_instance_id as instance_id
        union
        select i.instance_id from app.case_instances i where i.case_id = c.id
      ) inst
      join operaton.act_hi_actinst a on a.root_proc_inst_id_ = inst.instance_id
      where (a.act_type_ = 'callActivity' and a.act_id_ like 'call\_%')
         or (
           a.act_type_ = 'exclusiveGateway' and a.act_id_ like 'skip\_%'
           -- in a main or sub-flow process, not in a stage's own process, where a decision or
           -- parallel block keyed `skip_<x>` is a gateway too: a stage's process is the one its
           -- `call_<stage>` called, keyed `<caller's key>__<stage>` (a sub-flow's isn't)
           and not exists (
             select 1 from operaton.act_hi_actinst u
             where u.root_proc_inst_id_ = a.root_proc_inst_id_
               and u.call_proc_inst_id_ = a.proc_inst_id_
               and a.proc_def_key_ = u.proc_def_key_ || '__' || substr(u.act_id_, 6)
           )
         )
    ) r
  ) f
  -- `since` filters the computed rows: it saves no work. Fine for KPIs (-infinity); push it into
  -- the scan before the relay reads this incrementally
  where f.changed > since;
end $$;

-- only zm_api calls it, with its own rights (security invoker), as the v1 functions
revoke all on function app.wh_v2_stages(timestamptz) from public;
grant execute on function app.wh_v2_stages(timestamptz) to zm_api;
