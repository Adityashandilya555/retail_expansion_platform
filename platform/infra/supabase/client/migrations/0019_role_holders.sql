-- 0019: who holds each designated role (#230). A role is a key of the active release's
-- `org.roles` (Operaton group `role__<key>`); the key isn't a foreign key, as the release is
-- where roles live. Managed on People by the client admin; a person's rows go with them.
create table app.role_holders (
  user_id uuid not null references app.users (id) on delete cascade,
  role    text not null,
  primary key (user_id, role)
);
create index role_holders_role on app.role_holders (role);
