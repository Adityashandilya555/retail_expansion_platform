-- 0079: a person looked at a screen of the draft and passed it (issue 740): one more kind of proof
-- record, with no path. `script` holds {screen, digest, as, by_name}: the digest is of what the screen
-- draws, so a changed screen is asked for again and one that came back by an undo isn't.
-- (0077 and 0078 are taken by open work.)
alter table app.draft_checks drop constraint draft_checks_kind_check;
alter table app.draft_checks add constraint draft_checks_kind_check
  check (kind in ('simulate', 'rule_test', 'look'));
create index draft_checks_looks on app.draft_checks ((script->>'screen')) where kind = 'look';
