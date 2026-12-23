-- 0066: "Taken by <name>" (issue 500). Whoever held an open step before is read from the outbox's
-- step events, by the person they are for: an index, or every inbox would scan the whole outbox.
create index events_step_lost on app.events ((payload ->> 'user'), id)
  where kind in ('step_taken', 'step_released', 'step_reassigned');
