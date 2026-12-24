-- 0060: why a check only warns, and who said so (review of #580). Null on a setting from before, or
-- on one that makes a check stricter. Every release it let through keeps both
-- (platform.releases.checks_passed). (0055 to 0059 are taken by open work.)
alter table app.check_settings add column reason text check (length(reason) between 1 and 500);
alter table app.check_settings add column set_name text;
