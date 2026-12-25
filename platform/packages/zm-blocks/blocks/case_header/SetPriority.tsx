import { Button, Group, Modal, Radio, Stack, Text, Textarea } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { notifyError, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import { LEVELS, PRIORITY, type CaseDetail, type PriorityLevel } from "../../src/cases";

/** The choice that gives the case back to its flow's own rule. */
const BY_RULE = "by_rule";

/** issue 558: set how urgent the case is, with a reason, mounted while its dialog is open; offered when the API says
 * `can_set_priority`. */
export function SetPriority({ c, onClose }: { c: CaseDetail; onClose: () => void }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [level, setLevel] = useState<string>(c.priority ?? "normal");
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const same = c.priority_by_hand && level === c.priority;
  const send = async () => {
    if (sending) return;
    setSending(true);
    setRefused(undefined);
    const failed = (why?: string | null) => {
      const message = why ?? "Couldn't set the priority.";
      setRefused(message);
      notifyError(message);
    };
    try {
      const { data, error } = await api.POST("/app/cases/{code}/priority", {
        params: { path: { code: c.code } },
        body: { level: level === BY_RULE ? null : (level as PriorityLevel), reason: reason.trim() },
      });
      if (!data) return failed(error?.detail);
      notifyInfo("Priority set", `${c.code}: ${PRIORITY[data.priority][1]}`);
      onClose();
      await Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } catch {
      failed(); // the connection dropped
    } finally {
      setSending(false);
    }
  };
  return (
    <Modal opened onClose={onClose} title={`Set priority: ${c.code}`}>
      <Stack gap="sm">
        <Radio.Group label="Priority" description="The case's steps take it, unless a step has its own." value={level} onChange={setLevel}>
          <Stack gap="xs" mt="xs">
            {LEVELS.map((l) => (
              <Radio key={l} value={l} label={PRIORITY[l][1]} />
            ))}
            {c.priority_by_hand && <Radio value={BY_RULE} label="As this flow's rule says" />}
          </Stack>
        </Radio.Group>
        <Textarea label="Reason" required value={reason} onChange={(e) => setReason(e.currentTarget.value)} />
        {refused && (
          <Text size="sm" c={TONE_COLORS.error} role="alert">
            {refused}
          </Text>
        )}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={!reason.trim() || same} loading={sending} onClick={() => void send()}>
            Set priority
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
