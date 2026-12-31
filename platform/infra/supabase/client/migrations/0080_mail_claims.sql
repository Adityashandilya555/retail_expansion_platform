-- 0080: a restart of the worker loses no email (issue 707). A mail is claimed here while it is being
-- sent, and is sent (`sent_at`; a reminder: `user_ids` null) only once the mail service took it. A
-- claim left behind lapses after 10 minutes; after 23 hours nobody tries it again (the service
-- forgets a mail's key after 24), and the owner's list of unsent mail has it.
alter table app.notifications add column claimed_at timestamptz;
alter table app.sla_notices add column claimed_at timestamptz;
-- the mailer reads what is unsent several times a pass
create index notifications_unsent on app.notifications (id) where channel = 'email' and sent_at is null;
