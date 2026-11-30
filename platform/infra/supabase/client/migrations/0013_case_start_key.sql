-- 0013: an Idempotency-Key on starting a case (#184). The client sends one key per opened start
-- form and keeps it across retries; a repeat by the same user returns the case the first request
-- started, so a 201 lost on the wire never makes a second site. Two requests with one key racing
-- each start a process instance; this index lets only one case in, and the loser deletes its
-- instance (tasks.start_case). Its code number is skipped: codes may have gaps (0004).
-- start_hash: the sha256 of the request's flow and values; the same key with other values is a
-- new request, refused (409) instead of answered with the first one's case.
alter table app.cases add column start_key text, add column start_hash text;
create unique index cases_start_key on app.cases (created_by, start_key) where start_key is not null;
