-- 0088: who opened a file and when, as a preview or a download (issue 804). Kept 12 months: the daily
-- storage cleanup deletes older lines (`files.forget_opens`).
create table app.file_opens (
  id        bigint generated always as identity primary key,
  file_id   uuid not null references app.files (id) on delete cascade,
  user_id   uuid not null,
  kind      text not null check (kind in ('preview', 'download')),
  opened_at timestamptz not null default now()
);
create index file_opens_file on app.file_opens (file_id, opened_at);
