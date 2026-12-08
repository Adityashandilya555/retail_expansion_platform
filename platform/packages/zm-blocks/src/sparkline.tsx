// A metric card's sparkline (S3-40): @mantine/charts, loaded only when a card draws one.
import { Sparkline } from "@mantine/charts";
import "@mantine/charts/styles.css";

export default function MetricSparkline({ data }: { data: number[] }) {
  return <Sparkline w={96} h={32} data={data} curveType="linear" fillOpacity={0.2} strokeWidth={1.5} color="var(--mantine-primary-color-filled)" aria-hidden />;
}
