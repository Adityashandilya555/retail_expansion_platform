-- 0048: the files of one slot's list share a version (issue 221). Committing a submission gives all
-- the new files of a slot the same next number in one statement (`zm_api.tasks._version_files`),
-- so two site photos are both version 1. 0012's unique (case_id, field, version) refused the second
-- one: the commit rolled back after the engine had completed the task, and the next step opened
-- with none of the step's values. Numbers can't race without the index: the commit takes them under
-- the case's row lock. The index stays, not unique, for the newest-version lookup.
drop index app.files_versions;
create index files_versions on app.files (case_id, field, version) where status = 'confirmed';
