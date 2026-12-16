-- 0039: changed decisions settled on a move (#367, after issue 366's rechecks).
-- `rechecks`: per case the owner moved with a changed rule that would decide otherwise now, the
-- choice made: {case_code: {choice: keep|reopen, stage, rechecks: [{kind, rule, stage, was, now}],
-- outcome}}. `reopen` reopens `stage` once the move finished; `outcome` says how that went (null:
-- not yet, or kept). Null for moves recorded before this migration.
alter table app.case_migrations add column rechecks jsonb;
