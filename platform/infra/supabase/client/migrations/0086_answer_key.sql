-- 0086: a colleague's answer sent again because the first reply was lost. `answer_key`: the
-- Idempotency-Key the answer came with, so the repeat is told "Sent" instead of "Not found". Null:
-- not answered yet, or answered before this.
alter table app.task_delegations add column if not exists answer_key text;
