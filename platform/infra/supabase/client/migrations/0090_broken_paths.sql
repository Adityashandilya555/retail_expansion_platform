-- 0090: a path that failed when it was tried isn't one nobody tried (issue 697). `broken`: where the
-- engine failed on the draft, why, and the mark of that move; null when it didn't, or when the script
-- was wrong. `passed`: the marks of the moves a run got past, so a later run clears what it mends.
alter table app.draft_checks add column broken jsonb;
alter table app.draft_checks add column passed text[] not null default '{}';
