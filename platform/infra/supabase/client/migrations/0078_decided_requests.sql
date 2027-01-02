-- 0078: the change requests an owner has answered (issue 700). Requests are in the control plane, but
-- their edits are here: both an answer and an edit take the draft's lock, so an edit the assistant is
-- still making for a request finds it answered and is refused, instead of landing after the answer.
create table app.decided_requests (
  change_request_id uuid primary key,
  decided_at        timestamptz not null default now()
);
