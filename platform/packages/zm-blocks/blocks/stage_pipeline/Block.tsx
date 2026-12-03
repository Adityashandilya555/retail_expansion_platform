import { Group, Paper, Text } from "@mantine/core";
import { Num } from "@zm/ui";
import { Failed, flowOf, Loading, useCases } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Props = { flow?: string };

/** stage_pipeline v1 (S2-12): a flow's stages in order with the cases open in each now, then the completed ones. */
export function StagePipeline({ props, ui, page }: BlockProps) {
  const flow = flowOf(ui, (props as Props).flow ?? page.flow);
  // the request case_table and kpi_strip make anyway (shared by its query key)
  const cases = useCases(flow?.key);
  if (!flow) throw new Error("the release has no flow");
  if (cases.isPending) return <Loading />;
  if (cases.isError) return <Failed message="Couldn't load the pipeline." onRetry={() => void cases.refetch()} />;

  const { rows, truncated } = cases.data;
  const plus = truncated ? "+" : "";
  const open = (stage: string) => rows.filter((c) => c.stages.some((s) => s.key === stage && s.state === "open")).length;
  const done = rows.filter((c) => c.status === "completed").length;
  const steps = [...flow.stages.map((s) => ({ key: s.key, label: s.name, count: open(s.key) })), { key: "@done", label: "Completed", count: done }];
  return (
    <Group component="ol" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label={`${flow.name} pipeline`} wrap="wrap">
      {steps.map((s, i) => (
        <Group component="li" key={s.key} gap="xs" wrap="nowrap">
          {i > 0 && (
            <Text c="dimmed" aria-hidden>
              →
            </Text>
          )}
          <Paper withBorder px="sm" py={6}>
            <Text size="xs" c="dimmed">
              {s.label}
            </Text>
            <Text fw={600} aria-label={`${s.count}${plus} ${flow.case_label.toLowerCase()}${s.count === 1 && !plus ? "" : "s"}`}>
              <Num value={s.count} />
              {plus}
            </Text>
          </Paper>
        </Group>
      ))}
    </Group>
  );
}
