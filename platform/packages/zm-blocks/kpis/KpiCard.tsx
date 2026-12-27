// A KPI card: a template (templates.json) filled with a KPI's figures, on one of the look's tones. It is drawn in
// spans, so a page can put it in a button or a link; the figure and its words say everything the drawing shows.
import { Paper, Skeleton, useMantineTheme, VisuallyHidden } from "@mantine/core";
import { ICONS, kpiToneVariables, motionOff, Num, useMotionLevel, type Accent, type KpiTone } from "@zm/ui";
import { ArrowDownRight, ArrowRight, ArrowUpRight, CalendarCheck, Hourglass, Ticket, TriangleAlert, type LucideIcon } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, type CSSProperties } from "react";
import { DRAWINGS } from "./drawings";
import type { KpiData } from "./drawings/shared";
import "./kpis.css";
import { captionOf, words, type KpiTemplate, type Nouns } from "./templates";

/** When a drawing moves past its arrival: never, while pointed at, or always. */
export const KPI_PLAY = ["still", "once", "hover", "always"] as const;
export type KpiPlay = (typeof KPI_PLAY)[number];

const MORE_ICONS: Record<string, LucideIcon> = { "calendar-check": CalendarCheck, hourglass: Hourglass, ticket: Ticket, "triangle-alert": TriangleAlert };

const inView = (el: Element) => {
  const { top, bottom } = el.getBoundingClientRect();
  return bottom >= 0 && top <= window.innerHeight;
};

/** Holds a card's drawing until the card is first in view, and rests its loops whenever it isn't. */
function useOnlyInView() {
  const ref = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    // before the first paint, so a card in view never shows finished and then starts over
    if (ref.current && !inView(ref.current)) ref.current.dataset.wait = "";
  }, []);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (typeof IntersectionObserver !== "function") {
      delete el.dataset.wait;
      return;
    }
    const watch = new IntersectionObserver(([entry]) => {
      if (!entry) return;
      if (entry.isIntersecting) {
        delete el.dataset.wait;
        delete el.dataset.off;
      } else el.dataset.off = "";
    });
    watch.observe(el);
    return () => watch.disconnect();
  }, []);
  return ref;
}

export type KpiCardProps = {
  template: KpiTemplate;
  /** Undefined: still loading. */
  data: KpiData | undefined;
  /** What the client calls its cases; "site" and "sites" unless given. */
  nouns?: Nouns;
  /** Replaces the template's own words. */
  label?: string;
  caption?: string;
  /** The footer: whose cases, over which period ("All sites, last 12 months"). */
  period?: string;
  /** The figure in the client's currency, in days, in percent; a plain number unless given. */
  format?: { currency?: boolean; decimals?: number; compact?: boolean };
  unit?: string;
  /** The change against the period before, and whether it is good news (null: neither). */
  delta?: { text: string; up: boolean | null; good: boolean | null } | null;
  tone?: KpiTone;
  /** One of the accents, instead of the person's own. */
  accent?: Accent;
  /** Else the look's motion level decides: `none` still, `subtle` while pointed at, `expressive` always. */
  play?: KpiPlay;
  /** It opens something (the page wraps it in the link or button). */
  opens?: boolean;
};

export function KpiCard({ template, data, nouns, label, caption, period, format, unit, delta, tone = "plain", accent, play, opens = false }: KpiCardProps) {
  const theme = useMantineTheme();
  const level = useMotionLevel();
  const ref = useOnlyInView();
  const { Drawing, wide } = DRAWINGS[template.drawing];
  const Icon = MORE_ICONS[template.icon] ?? ICONS[template.icon] ?? TriangleAlert;
  const playing = motionOff(level) ? "still" : (play ?? (level === "expressive" ? "always" : "hover"));
  const said = caption ?? (data && captionOf(template, data, nouns));
  // the units are ours, in the plural: "1 site", "1 day"
  const inUnit = unit ?? words(data?.value === 1 ? template.unit?.replace("{cases}", "{case}").replace(/(\w{2})s$/, "$1") : template.unit, nouns);
  const when = period ?? words(template.period, nouns);
  const Arrow = delta?.up == null ? ArrowRight : delta.up ? ArrowUpRight : ArrowDownRight;
  const change = delta && (
    <span className="k-delta" data-good={delta.good ?? undefined} title="Against the period before">
      <Arrow size={13} strokeWidth={2.4} aria-hidden />
      {delta.text}
      <VisuallyHidden component="span"> against the period before</VisuallyHidden>
    </span>
  );
  return (
    <Paper
      component="span"
      ref={ref}
      withBorder
      className="zm-kpi"
      data-tone={tone}
      data-play={playing}
      data-wide={wide || undefined}
      style={kpiToneVariables(theme, tone, accent) as CSSProperties}
    >
      <span className="k-head">
        <span className="k-icon">
          <Icon size={18} strokeWidth={1.9} aria-hidden />
        </span>
        <span className="k-label">{label ?? words(template.label, nouns)}</span>
        {opens && (
          <span className="k-open">
            <ArrowUpRight size={18} aria-hidden />
          </span>
        )}
      </span>
      <span className="k-body">
        <span className="k-say">
          {data === undefined ? (
            <Skeleton component="span" display="block" height={42} width={88} />
          ) : (
            <span className="k-figure">
              <Num value={data.value} ff="heading" animate {...template.format} {...format} />
              {inUnit && data.value !== null && <span className="k-unit">{inUnit}</span>}
            </span>
          )}
          {wide ? (
            <span className="k-line2">
              <span className="k-caption">{said ?? when}</span>
              {change}
            </span>
          ) : (
            said && <span className="k-caption">{said}</span>
          )}
        </span>
        <span className="k-art" aria-hidden>
          {data && data.value !== null && <Drawing data={data} options={template.options} />}
        </span>
      </span>
      {!wide && (
        <span className="k-foot">
          <span>{when}</span>
          {change}
        </span>
      )}
    </Paper>
  );
}
