-- 0021: due-soon reminders already sent (#219). The worker claims (Operaton task id, `remind:<window>`)
-- here before it emails, and deletes the claim when the send fails, so each reminder goes out once.
-- Operaton task ids aren't foreign keys (the engine is another database); a finished task's rows
-- are small and harmless.
create table app.sla_notices (
  operaton_task_id text not null,
  kind             text not null,
  sent_at          timestamptz not null default now(),
  primary key (operaton_task_id, kind)
);
