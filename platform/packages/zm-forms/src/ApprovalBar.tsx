import { Button, Group, Menu, Popover, Radio, Stack, Text } from "@mantine/core";
import { useState } from "react";

/** What an approval step offers besides its outcomes (task detail's `approval`, S2-11). */
export type ApprovalChoices = {
  /** Reject reasons: one is required with Reject when there are any. */
  reasons: { id: string; label: string }[];
};

type Outcome = { id: string; label: string };

export type ApprovalBarProps = {
  /** The approval step's outcomes, as compiled: `approve`, `reject`, and `send_back` or one `send_back__<task>` per target. */
  outcomes: Outcome[];
  choices: ApprovalChoices;
  /** The outcome being sent, if any: its button shows as loading, every other one is off. */
  pending: string | null;
  disabled?: boolean;
  onDecide: (outcome: string, reason?: string) => void;
};

const SEND_BACK = "send_back";

export type RejectButtonProps = {
  outcome: Outcome;
  /** One is required when there are any. */
  reasons: ApprovalChoices["reasons"];
  loading: boolean;
  disabled: boolean;
  onReject: (reason?: string) => void;
};

/** A rejection: an approval's Reject, or a task's button that rejects the case (issue 552). With reasons, it asks for
 * one of them first. */
export function RejectButton({ outcome, reasons, loading, disabled, onReject }: RejectButtonProps) {
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  // sending closes the reasons without taking focus back: the form may have just moved it to the comment it requires
  const [sent, setSent] = useState(false);

  function toggleReasons() {
    setSent(false);
    setRejecting((o) => !o);
  }

  function confirmReject() {
    if (!reason) return setMissing(true);
    setSent(true);
    setRejecting(false);
    onReject(reason);
  }

  if (reasons.length === 0)
    return (
      <Button variant="light" color="red" loading={loading} disabled={disabled} onClick={() => onReject()}>
        {outcome.label}
      </Button>
    );
  return (
    <Popover opened={rejecting} onChange={setRejecting} position="bottom-start" trapFocus returnFocus={!sent} withArrow>
      <Popover.Target>
        <Button variant="light" color="red" loading={loading} disabled={disabled} onClick={toggleReasons} aria-haspopup="dialog">
          {outcome.label} ▾
        </Button>
      </Popover.Target>
      <Popover.Dropdown>
        <Stack gap="xs">
          {/* one named radio group: arrow keys move between the reasons, read as "2 of 3" */}
          <Radio.Group
            label="Why reject it?"
            value={reason}
            onChange={(v) => {
              setReason(v);
              setMissing(false);
            }}
          >
            <Stack gap={6} mt={4}>
              {reasons.map((r) => (
                <Radio key={r.id} value={r.id} label={r.label} />
              ))}
            </Stack>
          </Radio.Group>
          {missing && (
            <Text size="xs" c="red" role="alert">
              Pick a reason
            </Text>
          )}
          <Text size="xs" c="dimmed">
            The comment above is required too.
          </Text>
          <Group justify="flex-end">
            <Button size="xs" color="red" onClick={confirmReject} disabled={disabled}>
              {outcome.label}
            </Button>
          </Group>
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}

/** An approval step's decisions (S2-11): Approve; Reject ▾ with a reason when the approval lists reasons; Send back, or
 * Send back ▾ when there are several places to send it to. The comment is the form's own field (required to reject or
 * send back, as the form says). */
export function ApprovalBar({ outcomes, choices, pending, disabled = false, onDecide }: ApprovalBarProps) {
  const approve = outcomes.find((o) => o.id === "approve");
  const reject = outcomes.find((o) => o.id === "reject");
  const backs = outcomes.filter((o) => o.id === SEND_BACK || o.id.startsWith(`${SEND_BACK}__`));
  const off = disabled || pending !== null;

  return (
    <Group>
      {approve && (
        <Button loading={pending === approve.id} disabled={off} onClick={() => onDecide(approve.id)}>
          {approve.label}
        </Button>
      )}
      {backs.length === 1 &&
        backs.map((o) => (
          <Button key={o.id} variant="default" loading={pending === o.id} disabled={off} onClick={() => onDecide(o.id)}>
            {o.label}
          </Button>
        ))}
      {backs.length > 1 && (
        <Menu position="bottom-start">
          <Menu.Target>
            <Button variant="default" loading={pending?.startsWith(SEND_BACK) ?? false} disabled={off} aria-haspopup="menu">
              Send back ▾
            </Button>
          </Menu.Target>
          <Menu.Dropdown>
            {backs.map((o) => (
              <Menu.Item key={o.id} onClick={() => onDecide(o.id)}>
                {o.label}
              </Menu.Item>
            ))}
          </Menu.Dropdown>
        </Menu>
      )}
      {reject && (
        <RejectButton outcome={reject} reasons={choices.reasons} loading={pending === reject.id} disabled={off} onReject={(reason) => onDecide(reject.id, reason)} />
      )}
    </Group>
  );
}
