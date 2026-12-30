// What a KPI card opens: what the figure means, and the records it was worked out from. Loaded on the first click.
import { Anchor, Group, Modal, Stack, Text } from "@mantine/core";
import { Link } from "react-router";
import { CaseStatus, currentStage, Failed, Loading, shortName, useCases, useKpis, type KpiView } from "./cases";
import { countsWhat, isKpi, type Metric } from "./metrics";
import type { AppUi } from "./registry";

export default function Sources({ metric: m, flow, view, onClose }: { metric: Metric; flow: AppUi["flows"][number]; view?: KpiView; onClose: () => void }) {
  const kpis = useKpis(isKpi(m.tile) ? [m.tile.kpi] : [], view, true);
  const cases = useCases(flow.key);
  const many = flow.case_label_plural.toLowerCase();
  const key = isKpi(m.tile) ? m.tile.kpi : null;
  const kpi = kpis.data?.find((k) => k.key === key);
  const codes = isKpi(m.tile) ? kpi?.cases : m.codes;
  const rows = new Map(cases.data?.rows.map((c) => [c.code, c]));
  const failed = kpis.isError ? kpis : cases.isError ? cases : null;
  const list = () => {
    if (failed) return <Failed message={`Couldn't load the ${many}.`} onRetry={() => void failed.refetch()} />;
    if (!codes || cases.isPending) return <Loading />;
    if (codes.length === 0 && !kpi?.others) return <Text c="dimmed">{`No ${many} to show yet: the figure fills in as they get there.`}</Text>;
    return (
      <Stack component="ul" gap={0} m={0} p={0} style={{ listStyle: "none" }} aria-label={`The ${many} it counts`}>
        {codes.map((code) => {
          const c = rows.get(code);
          const at = c && currentStage(c, m.within);
          return (
            <Group component="li" key={code} justify="space-between" wrap="nowrap" gap="sm" py="xs" style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
              <span>
                <Anchor component={Link} to={`/app/cases/${encodeURIComponent(code)}`} fw={550} onClick={onClose}>
                  {c?.title || code}
                </Anchor>
                <Text span display="block" size="xs" c="dimmed">
                  {[c?.title && code, at && shortName(flow, at.key)].filter(Boolean).join(" · ")}
                </Text>
              </span>
              {c && <CaseStatus c={c} flow={flow} />}
            </Group>
          );
        })}
      </Stack>
    );
  };
  return (
    <Modal opened onClose={onClose} title={m.label} size="lg">
      <Stack>
        <Text>{isKpi(m.tile) ? kpi?.definition : countsWhat(m.tile, flow)}</Text>
        {list()}
        {!!kpi?.others && <Text size="sm" c="dimmed">{`And ${kpi.others} more that you can't open.`}</Text>}
      </Stack>
    </Modal>
  );
}
