-- 0068: the priority someone set on a case by hand (issue 558). Null: its flow's `priority` says,
-- worked out from the case's latest values when it is read. Who set it, from what and why is an
-- `app.events` row of kind `priority_set`.
alter table app.cases add column priority text
  constraint cases_priority_check check (priority in ('low', 'normal', 'high', 'urgent'));
