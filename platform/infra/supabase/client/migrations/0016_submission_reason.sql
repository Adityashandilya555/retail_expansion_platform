-- 0016: a rejection's reason (#52, S2-11). An approval may list reject reasons; the approver
-- picks one (its id, from the release's `approval.reject_reasons`) besides the comment. No
-- decisions table (S3-D5): a decision is its submission.
alter table app.submissions add column reason text;
