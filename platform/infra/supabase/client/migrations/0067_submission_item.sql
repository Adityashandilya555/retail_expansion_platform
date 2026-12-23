-- 0067: which item of a for-each block a submission was for (issue 474), so a step that comes back
-- finds its own item's earlier answers and files, never another's. Null outside a for-each, and on
-- submissions made before this: those are never taken for an item's.
alter table app.submissions add column item text;
