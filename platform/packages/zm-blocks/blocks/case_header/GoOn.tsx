import { Button, Group, Modal, Stack, Text, Textarea } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { notifyError, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import type { CaseDetail } from "../../src/cases";

type Offer = CaseDetail["go_on"][number];

/** issue 775: a button for each step the case can go on without now, as the API lists them in `go_on`, and the reason
 * it asks for. The step stays open for its team. */
export function GoOn({ c }: { c: CaseDetail }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [picked, setPicked] = useState<Offer | null>(null);
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const close = () => {
    setPicked(null);
    setReason("");
    setRefused(undefined);
  };
  const send = async () => {
    if (!picked || sending) return;
    setSending(true);
    setRefused(undefined);
    const failed = (why?: string | null) => {
      const message = why ?? "Couldn't let this case go on.";
      setRefused(message);
      notifyError(message);
    };
    try {
      const { data, error } = await api.POST("/app/cases/{code}/go-on", {
        params: { path: { code: c.code } },
        body: { step: picked.step, reason: reason.trim() },
      });
      if (!data) return failed(error?.detail);
      notifyInfo(`Went on without ${picked.team}`, c.code);
      close();
      await Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } catch {
      failed(); // the connection dropped
    } finally {
      setSending(false);
    }
  };
  // a team may be late with two steps
  const named = (o: Offer) => (c.go_on.filter((x) => x.team === o.team).length > 1 ? `${o.team} (${o.name})` : o.team);
  return (
    <>
      {c.go_on.map((o) => (
        <Button key={o.step} variant="default" size="compact-sm" onClick={() => setPicked(o)}>
          Go on without {named(o)}
        </Button>
      ))}
      {picked && (
        <Modal opened onClose={close} title={`Go on without ${named(picked)}: ${c.code}`}>
          <Stack gap="sm">
            <Text size="sm">
              The case stops waiting for “{picked.name}”. That step stays open, and {picked.team} is told and can still do it.
            </Text>
            <Textarea label="Reason" required value={reason} onChange={(e) => setReason(e.currentTarget.value)} />
            {refused && (
              <Text size="sm" c={TONE_COLORS.error} role="alert">
                {refused}
              </Text>
            )}
            <Group justify="flex-end">
              <Button variant="default" onClick={close}>
                Cancel
              </Button>
              <Button disabled={!reason.trim()} loading={sending} onClick={() => void send()}>
                Go on
              </Button>
            </Group>
          </Stack>
        </Modal>
      )}
    </>
  );
}
