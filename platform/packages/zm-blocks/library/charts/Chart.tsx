import { Num, type KpiTone } from "@zm/ui";
import { Beam, useRounds } from "@zm/ui/kit";
import { Paper, useMantineTheme, VisuallyHidden } from "@mantine/core";
import { ArrowDownRight, ArrowRight, ArrowUpRight } from "lucide-react";
import { useMemo, useState, type CSSProperties, type ReactNode } from "react";
import type { ChartSettings } from "../settings";
import { chartVariables } from "./colours";
import { headline, nameOf, num, percent, sayer, sum, type ChartData, type ChartDelta, type Headline } from "./data";
import { Columns, India, Line, Rows } from "./drawings";
import "../../kpis/kpis.css";
import "../library.css";

type Props = {
  settings: ChartSettings;
  data: ChartData;
  /** Instead of the change worked out from the plan or the first point: against the period before. */
  delta?: ChartDelta | null;
  /** `map` only: a point's city, where its label isn't one. */
  cityOf?: (point: ChartData["points"][number]) => string;
};

/** The words a chart opens with: what it is about, the figure, how it stands and one sentence about it. */
function Head({ title, value, unit, delta, note, format }: Headline & { title: string; format?: ChartSettings["format"] }) {
  const Arrow = delta?.up == null ? ArrowRight : delta.up ? ArrowUpRight : ArrowDownRight;
  return (
    <header className="zl-chart-head">
      <div>
        <h2 className="k-label">{title}</h2>
        <p className="zl-chart-figure">
          <span className="k-figure">
            <Num value={value} ff="heading" animate {...(unit !== "%" && format)} />
            {unit && value !== null && <span className="k-unit">{unit}</span>}
          </span>
          {delta && (
            <span className="k-delta" data-good={delta.good ?? undefined}>
              <Arrow size={13} strokeWidth={2.4} aria-hidden />
              {delta.text}
            </span>
          )}
        </p>
      </div>
      {note && <p className="zl-chart-note">{note}</p>}
    </header>
  );
}

const Legend = ({ items }: { items: { label: string; on?: boolean }[] }) => (
  <p className="zl-legend">
    {items.map((x) => (
      <span key={x.label}>
        <i data-on={x.on || undefined} />
        {x.label}
      </span>
    ))}
  </p>
);

/** The figures behind a drawing, for assistive tech. */
function Table({ settings, data: { points, beside = [] } }: Pick<Props, "settings" | "data">) {
  const say = sayer(settings);
  const planned = points.some((p) => p.plan != null);
  return (
    <VisuallyHidden>
      <table>
        <caption>{settings.title}</caption>
        <thead>
          <tr>
            <th scope="col">Name</th>
            <th scope="col">{settings.value_label ?? "Value"}</th>
            {planned && <th scope="col">{settings.plan_label ?? "Plan"}</th>}
            {beside.map((b) => (
              <th key={b.key} scope="col">
                {b.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {points.map((p, i) => (
            <tr key={p.key}>
              <th scope="row">{nameOf(p)}</th>
              <td>{say(p.value)}</td>
              {planned && <td>{say(p.plan)}</td>}
              {beside.map((b) => (
                <td key={b.key}>{say(b.values[i])}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </VisuallyHidden>
  );
}

/** The card every chart sits on: the same panel, tones and corner as a KPI card, with a soft light in it. */
function Sheet({ settings, tone, children }: { settings: ChartSettings; tone: KpiTone; children: ReactNode }) {
  const theme = useMantineTheme();
  const { accent, blend, fill } = settings;
  const colours = useMemo(() => chartVariables(theme, tone, { accent, blend, fill }) as CSSProperties, [theme, tone, accent, blend, fill]);
  const { ref, run } = useRounds<HTMLDivElement>();
  return (
    <Paper component="section" ref={ref} withBorder className="zm-kpi zl-chart" data-tone={tone} data-design={settings.design} aria-label={settings.title} style={colours}>
      <i className="zl-orb" aria-hidden />
      {children}
      <Beam run={run} />
    </Paper>
  );
}

function CityMap({ settings, data, cityOf }: Props) {
  const points = useMemo(() => [...data.points].sort((a, b) => num(b.value) - num(a.value)), [data.points]);
  const [key, setKey] = useState<string>();
  const now = points.find((p) => p.key === key) ?? points[0];
  if (!now) return <Head title={settings.title} value={null} />;
  return (
    <div className="zl-map">
      <div className="zl-map-words">
        <Head title={`${settings.title}: ${nameOf(now)}`} value={now.value} unit={settings.unit} format={settings.format} note={`${percent(num(now.value), sum(points))}% of all.`} />
      </div>
      <India points={points} picked={now.key} onPick={setKey} nameOfCity={cityOf ?? ((p) => p.long ?? p.label)} />
      <div className="zl-glass zl-map-list">
        <Rows points={points.slice(0, 10)} settings={settings} fill={settings.fill} inside tall={false} picked={now.key} onPick={setKey} label={settings.title} />
      </div>
    </div>
  );
}

/** Draws the chart the settings ask for. */
export function Chart(props: Props) {
  const { settings, data, delta } = props;
  const { design, tone = design === "map" ? "deep" : "plain", title, format } = settings;
  const head = headline(design, data, settings);
  const top = <Head title={title} format={format} {...head} {...(delta !== undefined && { delta: delta ?? undefined })} />;
  const names = { value: settings.value_label ?? "Value", plan: settings.plan_label ?? "Plan" };
  const planned = data.points.some((p) => p.plan != null);
  return (
    <Sheet settings={settings} tone={tone}>
      {design === "map" ? (
        <CityMap {...props} />
      ) : (
        <>
          {top}
          {planned && (design === "skyline" || design === "terrace") && <Legend items={[{ label: names.value, on: true }, { label: names.plan }]} />}
          {data.points.length === 0 ? (
            <p className="zl-none">Nothing to show yet.</p>
          ) : design === "skyline" || design === "steps" ? (
            <Columns data={data} settings={settings} />
          ) : design === "line" ? (
            <Line data={data} settings={settings} />
          ) : (
            <Rows points={data.points} settings={settings} fill={settings.fill} inside={design === "ranked"} label={title} />
          )}
        </>
      )}
      <Table settings={settings} data={data} />
    </Sheet>
  );
}
