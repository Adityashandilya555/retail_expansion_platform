-- 0049: saves that keep failing after the engine took the step (issue 446). #26 completes the Operaton
-- task first and writes the values after (`zm_api.tasks.commit`); a write that fails every time left
-- the submission `completed` with only the reconciler's log saying so. Each failed commit by the
-- reconciler (or a Retry from Needs attention) now counts here: after `tasks.STUCK_AFTER` of them
-- the case is listed on Needs attention for the client admin and the owner.
alter table app.submissions add column commit_failures int not null default 0;
