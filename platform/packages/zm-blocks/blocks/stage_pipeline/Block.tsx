import { Box, Group, Paper, Stack, Text, Title } from "@mantine/core";
import { Num, StageIcon, TONE_COLORS } from "@zm/ui";
import { Failed, flowOf, Loading, runsOf, useCases } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Props = { flow?: string };

const LIST = { listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 4 } as const;

/** stage_pipeline v1 (S2-12): a flow's stages in order, a line each, with a bar for the cases open in it now, then
 * the completed ones; under a stage, how many cases skipped it or ended it rejected (issue 216), when any did. */
export function StagePipeline({ props, ui, page }: BlockProps) {
  const flow = flowOf(ui, (props as Props).flow ?? page.flow);
  // the request case_table and kpi_strip make anyway (shared by its query key)
  const cases = useCases(flow?.key);
  if (!flow) throw new Error("the release has no flow");
  if (cases.isPending) return <Loading />;
  if (cases.isError) return <Failed message="Couldn't load the pipeline." onRetry={() => void cases.refetch()} />;

  const { rows, truncated } = cases.data;
  const plus = truncated ? "+" : "";
  const count = (stage: string, state: string) => rows.filter((c) => c.stages.some((s) => s.key === stage && s.state === state)).length;
  const open = (stage: string) => count(stage, "open");
  const ended = (stage: string) =>
    (["skipped", "rejected"] as const)
      .map((state) => [state, count(stage, state)] as const)
      .filter(([, n]) => n > 0)
      .map(([state, n]) => `${n}${plus} ${state}`)
      .join(" · ");
  const done = rows.filter((c) => c.status === "completed").length;
  const noun = (n: number) => `${n}${plus} ${(n === 1 && !plus ? flow.case_label : flow.case_label_plural).toLowerCase()}`;
  const stages = flow.stages.map((s) => ({ ...s, count: open(s.key) }));
  const most = Math.max(1, ...stages.map((s) => s.count));
  const line = (key: string, label: string, n: number, icon?: string | null, ended?: string) => {
    const tint = key === "@done" ? `var(--mantine-color-${TONE_COLORS.success}-light)` : "var(--mantine-primary-color-light)";
    return (
      <Box
        component="li"
        key={key}
        px="xs"
        py={6}
        // the bar lies behind the name, so a long name and a short bar share a line
        style={{ borderRadius: "var(--mantine-radius-sm)", background: `linear-gradient(${tint}, ${tint}) no-repeat 0 0 / ${Math.min(100, (n / most) * 100)}% 100%` }}
      >
        <Group justify="space-between" wrap="nowrap" gap="xs">
          <Text size="sm" c={n === 0 ? "dimmed" : undefined}>
            {icon && <StageIcon name={icon} />}
            {label}
          </Text>
          <Text size="sm" fw={600} c={n === 0 ? "dimmed" : undefined} aria-label={noun(n)}>
            <Num value={n} />
            {plus}
          </Text>
        </Group>
        {ended && (
          <Text size="xs" c="dimmed">
            {ended}
          </Text>
        )}
      </Box>
    );
  };
  return (
    <Paper withBorder p="md">
      <Stack gap="sm">
        <Title order={3} size="h4">{`${flow.case_label_plural} by stage`}</Title>
        <ol style={LIST} aria-label={`${flow.name} pipeline`}>
          {runsOf(stages).flatMap((run) => {
            const lines = run.stages.map((s) => line(s.key, s.name, s.count, s.icon, ended(s.key)));
            // a sub-flow's stages sit under its name, as one item of the pipeline
            return run.name
              ? [
                  <li key={run.via}>
                    <Text size="xs" fw={600} px="xs" py={4}>
                      {run.name}
                    </Text>
                    <ol style={LIST}>{lines}</ol>
                  </li>,
                ]
              : lines;
          })}
          {line("@done", "Completed", done, "badge-check")}
        </ol>
      </Stack>
    </Paper>
  );
}
