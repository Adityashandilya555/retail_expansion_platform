// An answer one person replaced although another saved it while both had the step open, and a rule reads it (issue 644):
// both answers, both people and why, and what the case says now if that is something else, with Accept. Drawn on the case's page and under Needs attention.
import { Button, Group, Stack, Text } from "@mantine/core";
import type { components } from "@zm/api-client";
import type { FieldSchema } from "@zm/forms";
import { timeText } from "@zm/ui";
import { useState, type ReactNode } from "react";
import { FieldValue, HiddenValue } from "./cases";

export type Overwrite = components["schemas"]["OverwriteOut"];

/** `accept` saves it; `more`: what else can be done here, such as correcting the value. */
export function Replaced({ o, accept, more }: { o: Overwrite; accept: () => Promise<void>; more?: ReactNode }) {
  const [busy, setBusy] = useState(false);
  const value = (v: unknown) => (o.hidden ? <HiddenValue /> : <FieldValue flow={undefined} field={o.field} property={o.property as FieldSchema | null} type={o.type} unit={o.unit} value={v} />);
  const send = async () => {
    setBusy(true);
    try {
      await accept();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Stack gap={4} role="group" aria-label={`${o.label}: one answer replaced another`}>
      <Text size="sm">
        {o.had_by_name ?? "Someone"}: {value(o.had)}
      </Text>
      <Text size="sm">
        {o.by_name ?? "Someone"}, {timeText(o.at)}: {value(o.value)}
      </Text>
      {o.changed && (
        <Text size="sm" fw={600}>
          Now{o.now_by_name ? `, ${o.now_by_name}` : ""}: {value(o.now)}
        </Text>
      )}
      {o.reason && <Text size="sm">{`Why: ${o.reason}`}</Text>}
      {o.rules.length > 0 && <Text size="sm">{`Read by ${o.rules.join(", ")}`}</Text>}
      <Group gap="xs">
        <Button variant="default" size="compact-sm" loading={busy} onClick={() => void send()} aria-label={`Accept ${o.label}`}>
          Accept
        </Button>
        {more}
      </Group>
    </Stack>
  );
}
