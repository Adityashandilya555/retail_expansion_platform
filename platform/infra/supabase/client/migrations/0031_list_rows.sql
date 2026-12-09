-- 0031: data lists and lookups (S3-56). A list's columns are config in the release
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
-- the picker and the Lists page: one list's active rows, in label order (a search for text inside
-- the values is a contains match, which this index narrows to the list's active rows only)
create index list_rows_pick on app.list_rows (list_key, active, lower(label), id);

-- A lookup to a flow's cases (S3-56) reads them by flow, its codes and their order: the API reads
-- each case's state from Operaton's history of its `case_status` variable in the same query
-- (`zm_api.lookups.flow_cases`), no function, so the flow, codes and limit reach the planner.
create index cases_flow_code on app.cases (flow_key, code);
