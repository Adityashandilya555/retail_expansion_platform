// A tile as one of the design library's KPI cards: loaded lazily, only for a tile that names one.
import type { Accent, KpiTone } from "@zm/ui";
import { KpiCard, kpiTemplate, type KpiNeed } from "../../kpis";
import { MetricCard, wordOf, written, type Metric } from "../../src/metrics";

type Props = { metric: Metric; noun: string; card: string; tone?: KpiTone; accent?: Accent; on?: boolean; opens?: boolean };

export default function DesignedCard({ metric: m, noun, card, tone = "plain", accent, on = false, opens }: Props) {
  const template = kpiTemplate(card);
  const { value, of } = m;
  const series = (m.series ?? []).filter((n) => n !== null).length > 1 ? m.series : undefined;
  const groups = m.groups?.map((g) => ({ key: g.key ?? "", label: g.label, value: g.value }));
  const has: Record<KpiNeed, boolean> = { of: !!of, series: !!series, groups: !!groups?.length };
  // a drawing without its figures would show something that isn't so: then the plain card (with no figure at all, nothing is drawn)
  if (!template || (value != null && !template.needs.every((n) => has[n]))) return <MetricCard metric={m} icon on={on} />;
  const top = groups?.[0];
  return (
    <KpiCard
      template={template}
      data={value === undefined ? undefined : { value, of, series, groups }}
      label={m.label}
      // the template's own words are about its sample ("Being worked on right now"): these are about the figure
      caption={m.note ? m.note : of ? `Of ${of}${m.plus ? "+" : ""} ${m.tile.kind === "done" ? "" : "open "}${of === 1 && !m.plus ? (m.flow?.case_label.toLowerCase() ?? noun) : noun}` : top ? `Most: ${top.label}` : ""}
      period={[m.wide, m.plus && "At least"].filter(Boolean).join(", ")}
      unit={(value != null && wordOf(value, m.unit, m.fieldUnit)) || ""}
      format={written(value ?? 0, m.unit)}
      delta={m.delta}
      // picked: the strongest tone the card doesn't have already
      tone={on ? (tone === "solid" ? "deep" : "solid") : tone}
      accent={accent}
      opens={opens}
    />
  );
}
