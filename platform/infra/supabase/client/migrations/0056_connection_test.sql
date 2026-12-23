-- 0056: the last test call of a connection (#533), made by its owner in the console. Release to
-- client and `next_steps` read it and never call out themselves. Setting the connection again
-- clears it. `test_said` is our own words with the status at most: never the answer, the address
-- or the secret.
alter table app.connections
  add column tested_at timestamptz,
  add column test_ok   boolean,
  add column test_said text,
  add constraint connections_test_whole
    check (num_nulls(tested_at, test_ok, test_said) in (0, 3));
