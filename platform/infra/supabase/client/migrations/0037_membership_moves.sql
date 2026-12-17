-- 0037: org moves (#332). A release that changes the org moves people and their open tasks.
-- `membership_moves`: each membership a release moved (merged into a higher one included), so
-- People shows "Moved by release vN" and the old place is known for an undo. One row per person,
-- release and old department (a person holds a department once): a retried publish adds none.
create table app.membership_moves (
  id              bigserial primary key,
  release_version int not null references app.releases (version) on delete cascade,
  user_id         uuid not null references app.users (id) on delete cascade,
  from_department text not null,
  from_level      int not null check (from_level >= 1),
  to_department   text not null,
  to_level        int not null check (to_level >= 1),
  at              timestamptz not null default now(),
  unique (release_version, user_id, from_department)
);
create index membership_moves_user on app.membership_moves (user_id);
revoke update on app.membership_moves from zm_api;  -- history: written once

-- `task_group_moves`: per open task the candidate groups a release adds and removes, planned in
-- the publish transaction from the task's groups then, applied after the commit (`done_at`).
-- Applied by plan, never by mapping again: a renumbering is a permutation, so mapping a task's
-- groups twice would move it back.
create table app.task_group_moves (
  release_version int not null references app.releases (version) on delete cascade,
  task_id         text not null,
  add_groups      text[] not null,
  remove_groups   text[] not null,
  done_at         timestamptz,
  primary key (release_version, task_id)
);
create index task_group_moves_pending on app.task_group_moves (release_version) where done_at is null;
