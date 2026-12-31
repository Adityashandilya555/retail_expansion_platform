import { Badge, Button, Group, Paper, Select, SimpleGrid, Stack, Text } from "@mantine/core";
import { sortRows, StageTracker, type Column, type Sort } from "@zm/ui";
import { useState } from "react";
import { useNavigate } from "react-router";
import { CaseStatus, currentStage, Failed, fieldOf, isHidden, Loading, PriorityMark, shortName, startFieldText, trackerStages, type CaseRow, type FlowOf } from "../../src/cases";

type Flow = NonNullable<FlowOf>;

const casePath = (code: string) => `/app/cases/${encodeURIComponent(code)}`;

/** One case as a card (case_table `view: cards`, S3-40): its code, title, subtitle, where it is,
 * the stage strip, the page's other columns by name (`details`, issue 462), and History and Open. */
function CaseCard({ c, flow, stages, subtitleFields, details, onLeave }: { c: CaseRow; flow: Flow; stages?: string[]; subtitleFields: string[]; details: Column<CaseRow>[]; onLeave?: () => void }) {
  const navigate = useNavigate();
  const go = (to: string) => {
    onLeave?.();
    void navigate(to);
  };
  const subtitle = subtitleFields
    .filter((key) => isHidden(c, key) || (c.fields[key] !== null && c.fields[key] !== undefined && c.fields[key] !== ""))
    .map((key) => (isHidden(c, key) ? `${fieldOf(flow, key)?.label ?? key}: Hidden` : startFieldText(flow, key, c.fields[key])))
    .join(" · ");
  // the field that names the case (a "Site name" column) is already the card's title: the first text start field with a
  // value, as the API picks it. Another field that happens to read the same (a city) stays
  const titled = flow.start_fields.find((f) => f.type === "text" && c.fields[f.key])?.key;
  const lines = details.filter((d) => d.key !== titled);
  const at = currentStage(c, stages);
  const n = flow.stages.findIndex((s) => s.key === at?.key) + 1;
  return (
    <Paper component="article" withBorder p="md" aria-label={`${c.code} ${c.title}`}>
      <Stack gap="xs">
        <Group justify="space-between" gap="xs">
          <Group gap={6}>
            <Badge variant="light" ff="monospace">
              {c.code}
            </Badge>
            {c.business_code && (
              <Text size="xs" c="dimmed">
                {c.business_code}
              </Text>
            )}
          </Group>
          <Group gap={4}>
            <PriorityMark level={c.priority} />
            <CaseStatus c={c} flow={flow} />
          </Group>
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
        <div>
          <Group justify="space-between" wrap="nowrap" gap="xs">
            <Text size="sm">{at ? `At ${shortName(flow, at.key)}` : "Not started"}</Text>
            {n > 0 && (
              <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }}>
                {`${n} of ${flow.stages.length}`}
              </Text>
            )}
          </Group>
          <StageTracker compact stages={trackerStages(c.stages, flow)} label={`${c.code} stages`} />
        </div>
        {lines.length > 0 && (
          <Stack component="dl" gap={4} m={0}>
            {lines.map((d) => (
              <Group key={d.key} justify="space-between" wrap="nowrap" gap="xs">
                <Text component="dt" size="sm" c="dimmed">
                  {d.header}
                </Text>
                <Text component="dd" size="sm" m={0} ta="right" style={{ overflowWrap: "anywhere" }}>
                  {d.render?.(c)}
                </Text>
              </Group>
            ))}
          </Stack>
        )}
        <Group justify="flex-end" gap="xs">
          <Button size="xs" variant="subtle" onClick={() => go(`${casePath(c.code)}?tab=activity`)} aria-label={`History of ${c.code}`}>
            History
          </Button>
          <Button size="xs" variant="light" onClick={() => go(casePath(c.code))} aria-label={`Open ${c.code}`}>
            Open
          </Button>
        </Group>
      </Stack>
    </Paper>
  );
}

/** The cases as cards, with case_table's loading, error and empty states, sorted by any of its columns ("Sort by", as
 * a table's headers do; newest first until one is picked). */
export function CaseCards({
  rows,
  flow,
  stages,
  subtitleFields,
  columns,
  details,
  loading,
  error,
  onRetry,
  emptyText,
  onLeave,
}: {
  rows: CaseRow[];
  flow: Flow;
  /** The table's `stages`: a card says which of these its case is in. */
  stages?: string[];
  subtitleFields: string[];
  columns: Column<CaseRow>[];
  details: Column<CaseRow>[];
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  emptyText: string;
  /** Before a card opens its case. */
  onLeave?: () => void;
}) {
  const [sort, setSort] = useState<Sort>(null);
  if (error) return <Failed message={error} onRetry={onRetry} />;
  if (loading) return <Loading />;
  if (rows.length === 0)
    return (
      <Text c="dimmed" ta="center" py="xl">
        {emptyText}
      </Text>
    );
  return (
    <Stack gap="sm">
      <Group gap="xs" align="flex-end">
        <Select
          label="Sort by"
          placeholder="Newest first"
          data={columns.filter((x) => x.sortValue).map((x) => ({ value: x.key, label: x.header }))}
          value={sort?.key ?? null}
          onChange={(key) => setSort(key ? { key, dir: sort?.dir ?? "ascending" } : null)}
          clearable
          w={180}
        />
        {sort && (
          <Button variant="default" onClick={() => setSort({ ...sort, dir: sort.dir === "ascending" ? "descending" : "ascending" })}>
            {sort.dir === "ascending" ? "Ascending" : "Descending"}
          </Button>
        )}
      </Group>
      <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="sm">
        {sortRows(rows, columns, sort).map((c) => (
          <CaseCard key={c.code} c={c} flow={flow} stages={stages} subtitleFields={subtitleFields} details={details} onLeave={onLeave} />
        ))}
      </SimpleGrid>
    </Stack>
  );
}
