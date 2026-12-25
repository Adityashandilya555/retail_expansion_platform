-- 0070: whose the step was when it was submitted (#506): {"assignee": id or null, "offered":
-- [[group, person], …]}. The reconciler retries a submission only while the step is still theirs.
-- Null: submitted before this column. (0068 and 0069 belong to #558 and #465.)
alter table app.submissions add column assignment jsonb;
