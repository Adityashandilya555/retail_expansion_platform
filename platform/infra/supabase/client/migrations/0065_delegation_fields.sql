-- 0065: which fields a colleague was asked for (issue 554). `fields`: the keys the holder picked in
-- "Ask a colleague", a JSON list; the colleague fills only those. Null: any field, as every
-- question before this.
alter table app.task_delegations add column fields jsonb;
