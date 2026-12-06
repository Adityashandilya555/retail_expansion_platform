import { Group, Paper, Stack, Text } from "@mantine/core";
import { Num } from "@zm/ui";
import { Failed, flowOf, Loading, runsOf, useCases } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Props = { flow?: string };

/** stage_pipeline v1 (S2-12): a flow's stages in order with the cases open in each now, then the completed ones;
 * under a stage, how many cases skipped it or ended it rejected (issue 216), when any did. */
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
  const steps = [
    ...flow.stages.map((s) => ({ key: s.key, label: s.name, count: open(s.key), ended: ended(s.key), via: s.via, via_name: s.via_name })),
    { key: "@done", label: "Completed", count: done, ended: "", via: null, via_name: null },
  ];
  const label = (count: number) => `${count}${plus} ${flow.case_label.toLowerCase()}${count === 1 && !plus ? "" : "s"}`;
  const arrow = (
    <Text c="dimmed" aria-hidden>
      →
    </Text>
  );
  const step = (s: (typeof steps)[number], arrowed: boolean) => (
    <Group component="li" key={s.key} gap="xs" wrap="nowrap">
      {arrowed && arrow}
      <Paper withBorder px="sm" py={6}>
        <Text size="xs" c="dimmed">
          {s.label}
        </Text>
        <Text fw={600} aria-label={label(s.count)}>
          <Num value={s.count} />
          {plus}
        </Text>
        {s.ended && (
          <Text size="xs" c="dimmed">
            {s.ended}
          </Text>
        )}
      </Paper>
    </Group>
  );
  const runs = runsOf(steps);
  return (
    <Group component="ol" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label={`${flow.name} pipeline`} wrap="wrap">
      {runs.flatMap((run, r) => {
        const at = runs.slice(0, r).reduce((n, x) => n + x.stages.length, 0); // stages before this run
        // a sub-flow's stages sit under its name, as one item of the pipeline
        if (!run.name) return run.stages.map((s, i) => step(s, at + i > 0));
        return [
          <Group component="li" key={run.via} gap="xs" wrap="nowrap" align="flex-start">
            {at > 0 && arrow}
            <Stack gap={2}>
              <Text size="xs" fw={600}>
                {run.name}
              </Text>
              <Group component="ol" gap="xs" m={0} p={0} style={{ listStyle: "none" }} wrap="wrap">
                {run.stages.map((s, i) => step(s, i > 0))}
              </Group>
            </Stack>
          </Group>,
        ];
      })}
    </Group>
  );
}
