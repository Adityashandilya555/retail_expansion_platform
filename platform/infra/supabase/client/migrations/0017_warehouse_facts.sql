-- 0017: the warehouse relay's fact contract (S2-27, #50). The worker reads these, as zm_api, and
-- copies the rows into `wh` on the platform project. Versioned names: a change that drops or
-- retypes a column is a new `wh_v2_*`, never an edit of v1.
--
-- Functions, not views: a view on operaton.act_hi_* can't be created before Operaton has made its
-- tables, and provisioning migrates the vault before Operaton first starts. plpgsql resolves the
-- tables when called. `since` returns the rows changed after it (`changed_at`).
--
-- Only ids, keys, times, the outcome and counts: no names, emails, free text, field values or
-- file keys. Operaton's own tables stay behind this: an upgrade that changes them changes these
-- bodies, not their columns. A case changes `changed_at` through its Operaton history only, and a
-- deleted case stays in `wh` (nothing deletes cases yet).
-- shortcut: Operaton writes `timestamp` without a zone, read here as UTC (the engine's JVM runs
-- in UTC on Railway and in compose); set the JVM's zone explicitly if that ever changes.

create function app.wh_v1_cases(since timestamptz)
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
        when p.state_ = 'COMPLETED' then 'completed'
        when p.state_ in ('EXTERNALLY_TERMINATED', 'INTERNALLY_TERMINATED') then 'closed'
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

create function app.wh_v1_tasks(since timestamptz)
returns table (
  case_id         uuid,
  task_id         text,          -- Operaton's task id
  task_def_key    text,
  stage           text,
  department      text,          -- the stage's department in the case's release
  level           int,           -- from its candidate group `<dept>__L<n>`; null for a picked person
  created_at      timestamptz,
  ended_at        timestamptz,
  duration_ms     bigint,
  outcome         text,          -- the committed submission's outcome key, if any
  send_back_count int,           -- earlier runs of the same step, in the same stage, in the case
  changed_at      timestamptz
)
language plpgsql stable set search_path = '' as $$
#variable_conflict use_column
begin
  return query
  select * from (
    select
      c.id,
      t.id_::text,
      t.task_def_key_::text,
      st.stage,
      (
        select s ->> 'department'
        from jsonb_array_elements(r.workflow -> 'flows') fl,
             jsonb_array_elements(fl -> 'stages') s
        where fl ->> 'key' = c.flow_key and s ->> 'key' = st.stage
        limit 1
      ),
      (
        select substring(l.group_id_ from '__L([1-9][0-9]*)$')::int
        from operaton.act_hi_identitylink l
        -- root_proc_inst_id_ first: Operaton indexes it (ACT_IDX_HI_IDENT_LNK_ROOT_PI), not task_id_
        where l.root_proc_inst_id_ = t.root_proc_inst_id_ and l.task_id_ = t.id_
          and l.type_ = 'candidate' and l.operation_type_ = 'add'
          and l.group_id_ ~ '__L[1-9][0-9]*$'
        order by l.timestamp_
        limit 1
      ),
      t.start_time_ at time zone 'UTC',
      t.end_time_ at time zone 'UTC',
      t.duration_,
      sub.outcome,
      (
        select count(*)::int from operaton.act_hi_taskinst e
        where e.root_proc_inst_id_ = t.root_proc_inst_id_ and e.proc_def_key_ = t.proc_def_key_
          and e.task_def_key_ = t.task_def_key_
          and (e.start_time_, e.id_) < (t.start_time_, t.id_)
      ),
      greatest(t.start_time_ at time zone 'UTC', t.end_time_ at time zone 'UTC', sub.updated_at)
        as changed
    from app.cases c
    join operaton.act_hi_procinst p on p.id_ = c.process_instance_id
    join operaton.act_hi_taskinst t on t.root_proc_inst_id_ = c.process_instance_id
    join app.releases r on r.version = c.release_version
    cross join lateral (
      select nullif(substr(t.proc_def_key_, length(p.proc_def_key_) + 3), '')::text as stage
    ) st
    left join lateral (
      select x.outcome, x.updated_at from app.submissions x
      where x.operaton_task_id = t.id_ and x.status = 'committed'
      order by x.updated_at desc
      limit 1
    ) sub on true
  ) f
  where f.changed > since;
end $$;

-- only zm_api calls them; they run with its rights (security invoker): its reads in app and operaton
revoke all on function app.wh_v1_cases(timestamptz), app.wh_v1_tasks(timestamptz) from public;
grant execute on function app.wh_v1_cases(timestamptz), app.wh_v1_tasks(timestamptz) to zm_api;
