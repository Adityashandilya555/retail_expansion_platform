// /dev/library?page=colours: six charts on one page, each in its own colour. Pick a set for all, or a colour for one.
import { Popover, SimpleGrid, Stack, UnstyledButton } from "@mantine/core";
import { BLENDS, CHART_FILLS, CHART_SET_USES, CHART_SETS, Chart, chartColour, colourCharts, type Blend, type ChartData, type ChartSet, type ChartSettings } from "@zm/blocks/library";
import { ACCENTS, KPI_TONES, PageHeader, type Accent, type KpiTone } from "@zm/ui";
import { KitTabs } from "@zm/ui/kit";
import { ChevronDown } from "lucide-react";
import { useState } from "react";
import { Choice, sentence, words } from "./parts";
import { fitOut, opened, reached, reasons, sites, spend } from "./samples";

const CHARTS: { settings: ChartSettings; data: ChartData }[] = [
  { settings: { block: "chart", design: "skyline", title: "Stores opened this year", value_label: "Opened", plan_label: "Plan", better: "more" }, data: opened },
  { settings: { block: "chart", design: "line", title: "Fit-out time", value_label: "Fit-out", unit: "days", better: "less" }, data: fitOut },
  { settings: { block: "chart", design: "ranked", title: "Sites turned down", unit: "sites" }, data: reasons },
  { settings: { block: "chart", design: "steps", title: "Proposals that became stores" }, data: { points: reached(sites) } },
  { settings: { block: "chart", design: "terrace", title: "Spent on new stores", value_label: "Spent", plan_label: "Budget", format: { currency: true, compact: true }, better: "less" }, data: spend },
  { settings: { block: "chart", design: "skyline", title: "Stores opened, by month", value_label: "Opened" }, data: { points: opened.points.map(({ key, label, long, value }) => ({ key, label, long, value })) } },
];
const SETS = Object.keys(CHART_SETS) as ChartSet[];
const BLEND_NAMES = Object.keys(BLENDS) as Blend[];
const isBlend = (name: string): name is Blend => name in BLENDS;
/** The shade a plain card draws it in. */
const shade = (accent: string) => `light-dark(var(--mantine-color-${accent}-6), var(--mantine-color-${accent}-4))`;
const paint = (name: string) => (isBlend(name) ? `linear-gradient(110deg, ${BLENDS[name].map(shade).join(", ")})` : shade(name));

const Swatches = ({ names, value, onPick }: { names: readonly (Accent | Blend)[]; value?: string; onPick: (name: Accent | Blend) => void }) => (
  <div className="dl-swatches">
    {names.map((name) => (
      <UnstyledButton key={name} className="dl-swatch" aria-pressed={name === value} onClick={() => onPick(name)}>
        <i style={{ background: paint(name) }} />
        {sentence(name)}
      </UnstyledButton>
    ))}
  </div>
);

export function Colours({ first }: { first?: string | null }) {
  const [set, setSet] = useState<ChartSet>(SETS.find((s) => s === first) ?? "market");
  const [charts, setCharts] = useState(() => colourCharts(CHARTS.map((c) => c.settings), set));
  const [tone, setTone] = useState<KpiTone>("plain");
  const [fill, setFill] = useState<(typeof CHART_FILLS)[number]>("solid");
  const pickSet = (key: string) => {
    const next = SETS.find((s) => s === key) ?? set;
    setSet(next);
    setCharts((all) => colourCharts(all, next, { keep: false }));
  };
  const pickOne = (at: number, name: Accent | Blend) =>
    setCharts((all) =>
      all.map((c, i) => {
        if (i !== at) return c;
        const own = { ...c };
        delete own.accent;
        delete own.blend;
        delete own.fill;
        return isBlend(name) ? { ...own, fill: "blend", blend: name } : { ...own, accent: name };
      }),
    );
  return (
    <Stack gap="md">
      <PageHeader title="Chart colours" description="A set gives every chart on a page its own colour. The colour stays with its chart when others come or go, and any one can be changed." />
      <div className="dl-sets">
        {SETS.map((key) => (
          <UnstyledButton key={key} className="dl-set" aria-pressed={key === set} onClick={() => pickSet(key)}>
            <span className="dl-set-row">
              {CHART_SETS[key].map((name) => (
                <i key={name} style={{ background: paint(name) }} />
              ))}
            </span>
            <strong>{sentence(key)}</strong>
            <span>{CHART_SET_USES[key]}</span>
          </UnstyledButton>
        ))}
      </div>
      <div className="dl-choices">
        <Choice label="Card">
          <KitTabs size="sm" label="Card" value={tone} onChange={(v) => setTone(KPI_TONES.find((t) => t === v) ?? "plain")} tabs={words(KPI_TONES)} />
        </Choice>
        <Choice label="Fill, where it isn't a blend">
          <KitTabs size="sm" label="Fill" value={fill} onChange={(v) => setFill(CHART_FILLS.find((f) => f === v) ?? "solid")} tabs={words(CHART_FILLS.filter((f) => f !== "blend"))} />
        </Choice>
      </div>
      <SimpleGrid cols={{ base: 1, md: 2, xl: 3 }} spacing="md" verticalSpacing="lg">
        {charts.map((settings, i) => {
          const name = chartColour(settings);
          return (
            <div key={settings.title} className="dl-coloured">
              <Chart settings={{ ...settings, tone, ...(settings.fill !== "blend" && { fill }) }} data={CHARTS[i]?.data ?? { points: [] }} />
              <Popover width={340} position="bottom-start" shadow="md">
                <Popover.Target>
                  <UnstyledButton className="dl-swatch" aria-label={`Colour of ${settings.title}: ${name}`}>
                    <i style={{ background: name && paint(name) }} />
                    {name && sentence(name)}
                    <ChevronDown size={14} aria-hidden />
                  </UnstyledButton>
                </Popover.Target>
                <Popover.Dropdown>
                  <Swatches names={ACCENTS} value={name} onPick={(n) => pickOne(i, n)} />
                  <hr className="dl-line" />
                  <Swatches names={BLEND_NAMES} value={name} onPick={(n) => pickOne(i, n)} />
                </Popover.Dropdown>
              </Popover>
            </div>
          );
        })}
      </SimpleGrid>
      <code className="dl-code">{JSON.stringify(charts.map(({ title, accent, blend }) => ({ title, ...(blend ? { fill: "blend", blend } : { accent }) })))}</code>
    </Stack>
  );
}
