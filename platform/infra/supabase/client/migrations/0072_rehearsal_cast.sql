-- 0072: who the rehearsal cast made (issue 529), so that making it again can retire the test people
-- the draft no longer needs. Null: added by hand (or a real person), whom it never touches; an
-- added member's email can be the one the cast would give, so the email doesn't tell.
--   member:  made by the cast
--   retired: deactivated by it; the next cast that needs them brings them back
alter table app.users add column cast_as text
  constraint users_cast_as_check
  check (cast_as is null or (rehearsal and cast_as in ('member', 'retired')));

-- Those there are already: one cast adds its people in one transaction, so they share a time to
-- the microsecond; a member added by hand has a transaction of their own.
update app.users u set cast_as = 'member'
where u.rehearsal
  and exists (
    select 1 from app.users o
    where o.rehearsal and o.id <> u.id and o.created_at = u.created_at
  );
