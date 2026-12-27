-- 0072: the holidays a working-day deadline was counted with (issue 522), as `[["2026-12-14", null],
-- ["2026-12-15", "ka"]]` (date, region). When they are no longer the client's, the worker counts the
-- deadline again. `due_at` is what they came to. Null: set before this column; such a deadline
-- follows only the holidays changed after the worker's next pass.
alter table app.sla_adjusted add column holidays jsonb;
