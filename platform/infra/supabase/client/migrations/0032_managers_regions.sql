-- 0032: reporting managers and opt-in regions (issue 256).
-- `reports_to`: the person's reporting manager, set by the client admin on People; a manager_of
-- approver reads it when a case starts or a user field is submitted (a snapshot: a later change
-- doesn't move open tasks). Deleting the manager clears it.
alter table app.users
  add column reports_to uuid references app.users (id) on delete set null,
  add constraint users_reports_to_not_self check (reports_to is null or reports_to <> id);
create index users_reports_to on app.users (reports_to);

-- `region`: a key of the active release's `org.regions`, only when the client set regions; the
-- membership then also mirrors into the Operaton group `<dept>__L<n>__r_<region>`.
alter table app.memberships add column region text;
