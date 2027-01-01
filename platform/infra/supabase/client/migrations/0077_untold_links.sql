-- 0077: a waiting case Operaton refuses to continue (issue 724): how many passes in a row it did,
-- why the last time, and since when. From the third it is on Needs attention, and the other
-- waiting cases go on meanwhile.
alter table app.case_links
  add column failures      int not null default 0,
  add column last_error    text,                 -- the engine's words, for us only
  add column failing_since timestamptz;
-- The waits that aren't over: Needs attention looks for them every pass and in each open admin tab,
-- and a step that runs again for its older ones. Few wait at once, so it stays small.
create index case_links_waiting on app.case_links (parent_instance_id)
  where wait and notified_at is null;
