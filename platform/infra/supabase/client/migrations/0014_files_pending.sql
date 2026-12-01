-- 0014: the upload cap's count (#185). `zm_api.files.upload` counts one user's pending uploads of
-- the last PENDING_SECONDS under a per-user lock on every upload; without this index that count
-- reads every row of app.files. Partial: only pending rows, which confirm or rejection move out.
-- (0013 is #184's.)
create index files_pending on app.files (uploaded_by, created_at) where status = 'pending';
