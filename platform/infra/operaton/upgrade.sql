-- Operaton's upgrade scripts for a vault created by an older engine (#67), run by default.yml's spring.sql.init on every
-- start, before or after the engine's own schema-update (which only creates missing tables, never upgrades them).
-- A vault the engine hasn't created yet is left alone: the engine creates it current.
-- Each step runs only on a vault AT its starting version: its `from` version is in the schema log and its `to` version
-- isn't. So a restart re-runs nothing, and a vault created by a newer engine never gets an older step. Next upgrade: append
-- the image's sql/upgrade/postgres_engine_<from>_to_<to>.sql as one more `if <at from> then … end if;`, in version order.
do $$
begin
  if to_regclass('operaton.act_ge_schema_log') is null then
    return;
  end if;
  -- 2.1 -> 2.2: postgres_engine_7.24_to_7.25.sql (Operaton keeps Camunda's schema numbers), a schema-log row only
  if exists (select from operaton.act_ge_schema_log where version_ = '7.24.0')
     and not exists (select from operaton.act_ge_schema_log where version_ = '7.25.0') then
    insert into operaton.act_ge_schema_log values ('1400', current_timestamp, '7.25.0');
  end if;
end $$;
