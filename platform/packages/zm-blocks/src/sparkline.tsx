// A metric card's sparkline (S3-40): @mantine/charts, loaded only when a card draws one. `inert`, not just
// aria-hidden: the card says the figures, and the chart's svg is otherwise an unnamed tab stop.
import { Sparkline } from "@mantine/charts";
import "@mantine/charts/styles.css";

export default function MetricSparkline({ data }: { data: number[] }) {
  // drawn from its lowest point: 124 → 88 days is a fall to see, not a flat line high above 0
  const low = Math.min(...data);
  return <Sparkline w="100%" h={32} data={data.map((n) => n - low)} curveType="linear" fillOpacity={0.15} strokeWidth={1.5} color="var(--mantine-color-anchor)" inert />;
}
