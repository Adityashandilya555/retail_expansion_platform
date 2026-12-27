// case_search draws with the design library (@zm/blocks/library): loaded when a page places it, so the app's first load
// stays within its JS budget (apps/web/scripts/check-build.mjs).
import { lazy, Suspense } from "react";
import { Loading } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

const Drawn = lazy(() => import("./Block").then((m) => ({ default: m.CaseSearch })));

export function CaseSearch(props: BlockProps) {
  return (
    <Suspense fallback={<Loading />}>
      <Drawn {...props} />
    </Suspense>
  );
}
