import { Button, Group, Menu, Modal, Stack, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { notifyError, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import type { CaseDetail } from "../../src/cases";

type StartOffer = { rule: string; label: string; opens: "step" | "stage"; stages: string[] };

/** issue 394: the flow's start rules the user may use on this case now (the API decides: who, the
 * condition, the pending steps), each confirmed before it runs: an on-demand step, or a stage
 * started before the stages it waits for have ended. */
export function StartMenu({ c }: { c: CaseDetail }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [picked, setPicked] = useState<StartOffer | undefined>();
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const open = c.status === "open" && !c.on_hold && c.start_rules;
  const { data: offers = [] } = useQuery({
    queryKey: ["app", "case", c.code, "start-rules"],
    enabled: open,
    queryFn: async () => {
      const { data } = await api.GET("/app/cases/{code}/start-rules", { params: { path: { code: c.code } } });
      return (data ?? []) as StartOffer[];
    },
  });
  if (!open || offers.length === 0) return null;
  const names = new Map(c.stages.map((s) => [s.key, s.name]));
  const where = (o: StartOffer) => o.stages.map((s) => names.get(s) ?? s).join(", ");
  const close = () => {
    setPicked(undefined);
    setRefused(undefined);
  };
  const go = async (o: StartOffer) => {
    if (sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/app/cases/{code}/start-rules/{rule}", { params: { path: { code: c.code, rule: o.rule } } });
      if (!data) {
        const message = error?.detail ?? "Couldn't start it.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo(`Started: ${o.label}`, c.code);
      close();
      await Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm">
            Start
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {offers.map((o) => (
            <Menu.Item key={o.rule} onClick={() => setPicked(o)}>
              {o.label}
            </Menu.Item>
          ))}
        </Menu.Dropdown>
      </Menu>
      <Modal opened={picked !== undefined} onClose={close} title={picked ? `${picked.label}: ${c.code}` : ""}>
        {picked && (
          <Stack gap="sm">
            <Text size="sm">
              {picked.opens === "stage"
                ? `${where(picked)} starts now, beside the stages it normally waits for. It won't start again when they end.`
                : `Opens the step in ${where(picked)}.`}
            </Text>
            {refused && (
              <Text size="sm" c={TONE_COLORS.error} role="alert">
                {refused}
              </Text>
            )}
            <Group justify="flex-end">
              <Button variant="default" onClick={close}>
                Cancel
              </Button>
              <Button loading={sending} onClick={() => void go(picked)}>
                Start
              </Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </>
  );
}
