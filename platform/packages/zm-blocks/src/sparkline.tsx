// A metric card's sparkline (S3-40): @mantine/charts, loaded only when a card draws one. `inert`, not just
// aria-hidden: the card says the figures, and the chart's svg is otherwise an unnamed tab stop.
import { Sparkline } from "@mantine/charts";
import "@mantine/charts/styles.css";

export default function MetricSparkline({ data }: { data: (number | null)[] }) {
  // drawn from its lowest point: 124 → 88 days is a fall to see, not a flat line high above 0
  const low = Math.min(...data.filter((n) => n !== null));
  // a point without a figure (null: an average of nothing) is drawn over, from the one before it to the next
  return <Sparkline w="100%" h={32} data={data.map((n) => n === null ? null : n - low)} curveType="linear" fillOpacity={0.15} strokeWidth={1.5} color="var(--mantine-color-anchor)" inert />;
}
