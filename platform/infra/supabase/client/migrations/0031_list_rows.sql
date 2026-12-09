-- 0030: data lists and lookups (S3-56). A list's columns are config in the release
-- (`workflow.json` `lists`); its rows are data, edited by the client admin, so a new cost centre
-- needs no publish. Rows are deactivated, never deleted: a case that picked one keeps showing it.
create table app.list_rows (
  id         uuid primary key default gen_random_uuid(),
  list_key   text not null,
  "values"   jsonb not null default '{}' check (jsonb_typeof("values") = 'object'),
  label      text not null default '',  -- the row's text for search: its values, space-joined
  active     boolean not null default true,
  updated_by uuid,
  updated_at timestamptz not null default now()
);
-- the picker and the Lists page: one list's active rows, in label order, searched by prefix
create index list_rows_pick on app.list_rows (list_key, active, lower(label), id);

-- Which cases of a flow are open, completed or closed (S3-56: a lookup's `status`), read from
-- Operaton's history as `wh_v1_cases` reads it (0017): a function, not a view, because Operaton
-- makes its tables after this migration runs.
create function app.case_states(flow text)
returns table (case_id uuid, code text, state text)
language plpgsql stable set search_path = '' as $$
#variable_conflict use_column
begin
  return query
  select
    c.id,
    c.code,
    case
      when p.state_ = 'COMPLETED' then 'completed'
      when p.state_ in ('EXTERNALLY_TERMINATED', 'INTERNALLY_TERMINATED') then 'closed'
      else 'open'
    end
  from app.cases c
  join operaton.act_hi_procinst p on p.id_ = c.process_instance_id
  where c.flow_key = flow;
end $$;

revoke all on function app.case_states(text) from public;
grant execute on function app.case_states(text) to zm_api;
