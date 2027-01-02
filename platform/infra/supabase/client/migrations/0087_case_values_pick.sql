-- 0087: the cases that belong to a case (issue 728) are found by the pick that names it: its page
-- lists them at each visit, and `case_values_latest` only finds the values of a known case. Partial:
-- only a lookup to a flow holds such a pick, so every other value costs nothing here. A query must
-- repeat the `like` as it stands or the planner doesn't use the index (`zm_api.owned`).
create index case_values_pick on app.case_values ((value ->> 'id'), field)
  where value ->> 'source' like 'flow:%';
