-- 0063: reminders the mail service refused, or that wait for the mail settings (#472). A reminder has
-- no row of its own but its claim (0022), which a failed send dropped, so the owner never saw it. With
-- `user_ids` set the row is no claim: these people haven't got the mail yet, and the next pass may
-- take it. The worker drops the rows of reminders it no longer tries (the step is done, the due date
-- has passed). `sent_at` stays when it was first tried.
alter table app.sla_notices
  add column user_ids   uuid[],
  add column subject    text,
  add column send_error text,
  add column tried_at   timestamptz;
