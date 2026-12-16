-- 0039: proof records (#354). Each sandbox run the agent makes (`simulate_case`, `test_rule_table`)
-- on the draft, keyed by the draft's sha256 as `app.drafts` hashes it: an edit makes a new sha, so
-- what was proved before it no longer counts. `paths`: the path ids the run took
-- (`zm_schema.paths`); `paths_proved` lists the ones no run on the current draft took, as a
-- warning (Publish never refuses for it).
create table app.draft_checks (
  id            uuid primary key default gen_random_uuid(),
  draft_sha256  text not null,
  kind          text not null check (kind in ('simulate', 'rule_test')),
  flow_key      text,
  script        jsonb not null,
  paths         text[] not null default '{}',
  ok            boolean not null,
  created_by    uuid,
  created_at    timestamptz not null default now()
);

create index draft_checks_sha on app.draft_checks (draft_sha256);
