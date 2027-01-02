-- 0092: whether this database went back in time (issue 701). The worker counts up here and in the
-- platform each minute; after a restore the number here is the older one, and nothing is cleaned up
-- before a person has looked: every file uploaded since the restore point would look like rubbish.
create table app.time_mark (
  id   int primary key default 1 check (id = 1),
  mark bigint not null default 0
);
insert into app.time_mark default values;
