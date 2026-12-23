-- 0050: a role held for one region (#510). `region`: a key of the active release's
-- `org.regions`, set only for a role whose `sees` is `{region_from}` (Business admin for West);
-- its holder then sees the cases whose region field holds it. Null: no region, as every holding
-- before this (a region role held without one admits no region's cases).
alter table app.role_holders add column region text;
