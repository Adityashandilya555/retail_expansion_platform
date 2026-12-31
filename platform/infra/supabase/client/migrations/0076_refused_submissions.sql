-- 0076: the submissions that failed, for Needs attention's refused ones (issue 756): the worker looks
-- for them every pass, and so does each open admin tab. Few fail, so it stays small.
create index submissions_failed on app.submissions (created_at) where status = 'failed';
