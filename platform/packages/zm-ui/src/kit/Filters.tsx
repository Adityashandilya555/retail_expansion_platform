import { useState, type CSSProperties, type ReactNode } from "react";
import { useOwnColours } from "./Ground";

export type ChipOption = { value: string; label: string; count?: number; art?: ReactNode };

/** One filter as chips with counts; past `most` the rest wait behind "n more". One choice at a time, or none. */
export function FilterChips({ label, options, value, onChange, most = 6, bare = false }: { label: string; options: ChipOption[]; value?: string; onChange: (value: string | undefined) => void; most?: number; /** Without its heading (it still names the group). */ bare?: boolean }) {
  const own = useOwnColours();
  const [all, setAll] = useState(false);
  const hidden = options.length - most;
  const shown = all || hidden <= 0 ? options : options.filter((o, i) => i < most || o.value === value);
  return (
    <div className="zk zk-chips" role="group" aria-label={label} style={own}>
      {!bare && <p className="zk-label">{label}</p>}
      {shown.map((o) => (
        <button key={o.value} type="button" className="zk-chip" aria-pressed={o.value === value} disabled={o.count === 0 && o.value !== value} onClick={() => onChange(o.value === value ? undefined : o.value)}>
          {o.art}
          {o.count === undefined ? o.label : `${o.label} `}
          {o.count !== undefined && <b>{o.count}</b>}
        </button>
      ))}
      {hidden > 0 && (
        <button type="button" className="zk-chip" data-more="" aria-expanded={all} onClick={() => setAll(!all)}>
          {all ? "Fewer" : `${hidden} more`}
        </button>
      )}
    </div>
  );
}

const BARS = 14;

/** A number's range, drawn over how the results are spread. Two native sliders, so the keyboard works as everywhere. */
export function RangeFilter({ label, min, max, step, value, values, format, onChange }: { label: string; min: number; max: number; step: number; value?: [number, number]; /** The figure of everything the other filters leave. */ values: number[]; format: (n: number) => string; onChange: (value: [number, number] | undefined) => void }) {
  const own = useOwnColours();
  const [lo, hi] = value ?? [min, max];
  const width = (max - min) / BARS || 1;
  const bars = Array.from({ length: BARS }, () => 0);
  for (const v of values) {
    const i = Math.max(0, Math.min(BARS - 1, Math.floor((v - min) / width)));
    bars[i] = (bars[i] ?? 0) + 1;
  }
  const top = Math.max(1, ...bars);
  const at = (v: number) => `${((v - min) / (max - min || 1)) * 100}%`;
  const put = (a: number, b: number) => onChange(a <= min && b >= max ? undefined : [a, b]);
  const slider = { type: "range", min, max, step } as const;
  return (
    <div className="zk zk-range" role="group" aria-label={label} style={own}>
      <p className="zk-label">{label}</p>
      <div className="zk-bars" aria-hidden>
        {bars.map((n, i) => (
          <i key={i} data-in={(min + (i + 1) * width > lo && min + i * width < hi) || undefined} style={{ height: `${(n / top) * 100}%` }} />
        ))}
      </div>
      <div className="zk-track" style={{ "--lo": at(lo), "--hi": at(hi) } as CSSProperties}>
        <input {...slider} value={lo} aria-label={`Lowest ${label.toLowerCase()}`} aria-valuetext={format(lo)} onChange={(e) => put(Math.min(e.currentTarget.valueAsNumber, hi - step), hi)} />
        <input {...slider} value={hi} aria-label={`Highest ${label.toLowerCase()}`} aria-valuetext={format(hi)} onChange={(e) => put(lo, Math.max(e.currentTarget.valueAsNumber, lo + step))} />
      </div>
      <p className="zk-ends">
        <span>{format(lo)}</span>
        <span>{format(hi)}</span>
      </p>
    </div>
  );
}
