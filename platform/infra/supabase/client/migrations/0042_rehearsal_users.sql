-- 0040: rehearsal users (#358). While the client is a rehearsal (platform.clients.stage), everyone
-- added is created `active` with the client's test password and no invite; this marks them, so
-- a new test password re-hashes exactly them and the release purge (#363) knows who to remove.
alter table app.users add column rehearsal boolean not null default false;
