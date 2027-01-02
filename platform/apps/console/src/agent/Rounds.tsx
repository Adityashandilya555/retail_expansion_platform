// Where the guided setup is (issue 689), above the chat: its rounds, what is agreed in each, and what was said and
// isn't agreed yet, in the owner's words. Read from the saved draft, like the assistant's own card.
import { Button, Collapse, Group, List, Stack, Text } from "@mantine/core";
import type { components } from "@zm/api-client";
import { StatusPill, type StatusTone } from "@zm/ui";
import { ChevronDown } from "lucide-react";
import { useId, useState } from "react";

export type Round = components["schemas"]["SetupRound"];
const STATE: Record<Round["state"], [StatusTone, string]> = { settled: ["done", "Settled"], open: ["open", "Now"], waiting: ["queued", "Later"] };

function Items({ title, items, quoted = false }: { title: string; items: Round["agreed"]; quoted?: boolean }) {
  if (items.length === 0) return null;
  return (
    <div>
      <Text size="xs" fw={600}>
        {title}
      </Text>
      <List size="xs">
        {items.map((i) => (
          <List.Item key={i.ask}>
            <Text size="xs" c="dimmed" span>
              {i.ask}
            </Text>{" "}
            {quoted ? `"${i.answer}"` : i.answer || "Nothing"}
            {i.state === "default" && " (the default)"}
          </List.Item>
        ))}
      </List>
    </div>
  );
}

export function Rounds({ rounds }: { rounds: Round[] }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const at = rounds.findIndex((r) => r.state === "open");
  const said = rounds.reduce((n, r) => n + r.said.length, 0);
  const where = at < 0 ? "Setup: every round is settled" : `Round ${at + 1} of ${rounds.length}: ${rounds[at]?.title}`;
  return (
    <Stack gap={4} component="section" aria-label="Setup">
      <Group gap="xs">
        <Button variant="subtle" color="gray" size="compact-sm" px={4} aria-expanded={open} aria-controls={id} rightSection={<ChevronDown size={14} aria-hidden />} onClick={() => setOpen(!open)}>
          {where}
        </Button>
        {said > 0 && <StatusPill tone="warning">{`${said} said, not agreed yet`}</StatusPill>}
      </Group>
      <Collapse expanded={open} id={id}>
        <Stack gap="xs" component="ol" p={0} m={0} mah={280} style={{ listStyle: "none", overflowY: "auto" }}>
          {rounds.map((r, i) => (
            <Stack key={r.title} component="li" gap={4}>
              <Group gap="xs">
                <Text size="sm" fw={600}>
                  {i + 1}. {r.title}
                </Text>
                <StatusPill tone={STATE[r.state][0]}>{STATE[r.state][1]}</StatusPill>
              </Group>
              <Items title="Said, not agreed yet" items={r.said} quoted />
              <Items title="Agreed" items={r.agreed} />
              <Items title="For later" items={r.later} />
            </Stack>
          ))}
        </Stack>
      </Collapse>
    </Stack>
  );
}
