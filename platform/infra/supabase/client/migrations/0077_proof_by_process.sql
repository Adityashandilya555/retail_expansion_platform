-- 0077: a proof counts for as long as the process stays the same (issue 735), not only on the exact
-- draft it ran on: `process_sha256` is that draft's `zm_schema.process.digest`, which leaves out
-- names, labels, pages and KPIs. Null on earlier runs: those still match by `draft_sha256`.
alter table app.draft_checks add column process_sha256 text;
create index draft_checks_process on app.draft_checks (process_sha256);
