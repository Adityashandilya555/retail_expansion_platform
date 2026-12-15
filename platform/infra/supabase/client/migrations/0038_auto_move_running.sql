-- 0038: running sites follow a publish (issue 333). (0037 is the org moves', #332.)
-- `move_running`: the owner published this release with "Move running sites"; the worker's
-- reconcile pass moves the running cases of older releases that move cleanly to it, one move at a
-- time, and clears the flag once none is left to move (`zm_api.migration.auto_move`).
alter table app.releases add column move_running boolean not null default false;

-- `skipped`: per moved case, the steps of `to_version` it never reaches because it had passed
-- their place before the move: {case_code: [{stage, stage_name, task, name}]}. Null for moves
-- recorded before this migration.
alter table app.case_migrations add column skipped jsonb;
