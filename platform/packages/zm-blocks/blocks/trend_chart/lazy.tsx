// trend_chart draws with @mantine/charts and recharts: loaded when a page places it, so a page
// without a chart never requests them and the app's first load stays within its JS budget (S3-40,
// apps/web/scripts/check-build.mjs).
import { lazy, Suspense } from "react";
import { Loading } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

const Drawn = lazy(() => import("./Block").then((m) => ({ default: m.TrendChart })));

export function TrendChart(props: BlockProps) {
  return (
    <Suspense fallback={<Loading />}>
      <Drawn {...props} />
    </Suspense>
  );
}
