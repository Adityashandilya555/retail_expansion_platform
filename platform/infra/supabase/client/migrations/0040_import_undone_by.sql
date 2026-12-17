-- 0040: who undid an import and when (review of #346): Undo is one click from Past imports, so the
-- import keeps who used it. (0039 is the draft checks'.)
alter table app.imports add column undone_by uuid, add column undone_at timestamptz;
