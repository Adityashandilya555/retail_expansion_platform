-- 0062 (#556): a case that is being deleted holds its unique values until its row goes. Publishing a
-- changed rule makes every reservation again, and 0058's guard skipped such a case's: another case
-- could then take a value that is still there.
drop trigger skip_deleting on app.unique_values;
