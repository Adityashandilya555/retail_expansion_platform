-- 0023: comment threads on a case and on its tasks (#250). Whoever may see the case sees all of
-- its comments. A case comment has no task; a task comment names the Operaton task and its
-- definition key (Operaton's task ids aren't foreign keys: the engine is another database). Never
-- sent to Operaton: its comments, mentions and files stay here. Edited in place within 15 minutes
-- by the author (`edited_at`), never deleted; a case's rows go with it.
create table app.comments (
  id               bigint generated always as identity primary key,
  case_id          uuid not null references app.cases (id) on delete cascade,
  operaton_task_id text,
  task_def_key     text,
  author           uuid not null references app.users (id),
  body             text not null check (length(body) between 1 and 5000),
  mentions         uuid[] not null default '{}',
  file_ids         uuid[] not null default '{}',
  at               timestamptz not null default now(),
  edited_at        timestamptz,
  check ((operaton_task_id is null) = (task_def_key is null))
);
create index comments_case on app.comments (case_id, at);
