-- 0075: out-of-office windows end with the person and with their cover, and last at most 90 days
-- (issue 674, `zm_api.delegation.MAX_AWAY_DAYS`). Those stored before the rule are brought in line
-- once: someone inactive ends theirs, and a longer one ends 90 days from its start, or from today
-- if it has begun. The worker's sweep then takes back what an ended window's cover still holds.
delete from app.away a using app.users u
 where u.id in (a.user_id, a.cover) and u.status <> 'active';
update app.away set ends_on = greatest(starts_on, current_date) + 89
 where ends_on > greatest(starts_on, current_date) + 89;
