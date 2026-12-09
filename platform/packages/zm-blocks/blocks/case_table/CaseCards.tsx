import { Badge, Button, Group, Paper, SimpleGrid, Stack, Text } from "@mantine/core";
import { StageStrip, StatusPill, type Stage } from "@zm/ui";
import { useNavigate } from "react-router";
import { currentStage, Failed, Loading, overdueStage, startFieldText, STATUS, type CaseRow, type FlowOf } from "../../src/cases";

type Flow = NonNullable<FlowOf>;

/** The case's stages for the strip, with the flow's short names and icons (S3-40). */
export function stripStages(c: CaseRow, flow: Flow): Stage[] {
  return c.stages.map((s) => {
    const own = flow.stages.find((f) => f.key === s.key);
    return { key: s.key, label: s.name, state: s.state, short: own?.short, icon: own?.icon };
  });
}

const casePath = (code: string) => `/app/cases/${encodeURIComponent(code)}`;

/** One case as a card (case_table `view: cards`, S3-40): its code, title, subtitle, where it is,
 * the stage strip, and History and Open. */
function CaseCard({ c, flow, subtitleFields }: { c: CaseRow; flow: Flow; subtitleFields: string[] }) {
  const navigate = useNavigate();
  const subtitle = subtitleFields
    .filter((key) => c.fields[key] !== null && c.fields[key] !== undefined && c.fields[key] !== "")
    .map((key) => startFieldText(flow, key, c.fields[key]))
    .join(" · ");
  const at = currentStage(c.stages);
  const late = overdueStage(c, flow);
  return (
    <Paper component="article" withBorder p="md" aria-label={`${c.code} ${c.title}`}>
      <Stack gap="xs">
        <Group justify="space-between" wrap="nowrap" gap="xs">
          <Badge variant="light" radius="sm" tt="none" ff="monospace">
            {c.code}
          </Badge>
          {late ? <StatusPill tone="warning">{`Overdue in ${late.name}`}</StatusPill> : <StatusPill tone={STATUS[c.status][0]}>{STATUS[c.status][1]}</StatusPill>}
        </Group>
        <div>
          <Text fw={600} lineClamp={1}>
            {c.title}
          </Text>
          {subtitle && (
            <Text size="sm" c="dimmed" lineClamp={1}>
              {subtitle}
            </Text>
          )}
        </div>
        <Text size="sm">{at ? `At ${flow.stages.find((s) => s.key === at.key)?.short ?? at.name}` : "Not started"}</Text>
        <StageStrip stages={stripStages(c, flow)} label={`${c.code} stages`} />
        <Group justify="flex-end" gap="xs">
          <Button size="xs" variant="subtle" onClick={() => navigate(`${casePath(c.code)}?tab=activity`)} aria-label={`History of ${c.code}`}>
            History
          </Button>
          <Button size="xs" variant="light" onClick={() => navigate(casePath(c.code))} aria-label={`Open ${c.code}`}>
            Open
          </Button>
        </Group>
      </Stack>
    </Paper>
  );
}

/** The cases as cards, with case_table's loading, error and empty states. */
export function CaseCards({
  rows,
  flow,
  subtitleFields,
  loading,
  error,
  onRetry,
  emptyText,
}: {
  rows: CaseRow[];
  flow: Flow;
  subtitleFields: string[];
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  emptyText: string;
}) {
  if (error) return <Failed message={error} onRetry={onRetry} />;
  if (loading) return <Loading />;
  if (rows.length === 0)
    return (
      <Text c="dimmed" ta="center" py="xl">
        {emptyText}
      </Text>
    );
  return (
    <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="sm">
      {rows.map((c) => (
        <CaseCard key={c.code} c={c} flow={flow} subtitleFields={subtitleFields} />
      ))}
    </SimpleGrid>
  );
}
