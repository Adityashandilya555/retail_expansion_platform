-- 0051: unique fields (#481). A flow's `unique` rules name fields no two cases may both hold (a
-- site's CA code, an address + city). Each case's value of each rule is one row here, so the
-- database itself refuses a second holder, however two requests race. (0049 and 0050 are taken by
-- open work.) `rule` is `<flow>.<key>`; `fingerprint` the compared value's hash
-- (`zm_schema.uniques`), of fixed length because an index can't hold a long address.
create table app.unique_values (
  id            bigint generated always as identity primary key,
  rule          text not null,
  fingerprint   text not null,
  case_id       uuid not null references app.cases (id) on delete cascade,
  -- set while a step's submission waits for the engine: gone if it fails, cleared once committed
  submission_id uuid references app.submissions (id) on delete cascade,
  -- another case held the value first: allowed by `on_clash: warn`, or already so when the rule
  -- was published. Whoever approves next accepts it, with a reason
  clash         boolean not null default false,
  accepted_by   uuid references app.users (id),
  accepted_reason text check (length(accepted_reason) <= 1000),
  accepted_at   timestamptz,
  accepted_submission uuid references app.submissions (id) on delete set null,
  created_at    timestamptz not null default now(),
  unique (case_id, rule, fingerprint),
  check ((accepted_at is null) = (accepted_reason is null))
);
create unique index unique_values_one_holder on app.unique_values (rule, fingerprint)
  where not clash;
create index unique_values_same on app.unique_values (rule, fingerprint);
create index unique_values_submission on app.unique_values (submission_id)
  where submission_id is not null;

-- the owner's "keep them" for cases that already clash under a rule about to be published, made
-- in the owner console. `clashes` names exactly what was seen: a new clash asks again. Publish
-- deletes them once a release carries the rule.
create table app.unique_decisions (
  rule       text primary key,
  clashes    text not null,
  decided_by uuid,                                  -- platform owner (platform.owners.id)
  decided_at timestamptz not null default now()
);
