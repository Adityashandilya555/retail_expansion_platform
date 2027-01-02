import { Stack, Title } from "@mantine/core";
import { lazy, Suspense } from "react";
import { useSearchParams } from "react-router";
import { Loading, WithCase } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

const CommentThread = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.CommentThread })));

/** case_comments v1 (S3-52): the whole thread of the case, case and task comments together (those of
 * submitted steps too). `?comment=<id>` (a mention's notice) scrolls to that comment and marks it. */
export function CaseComments({ ui, page }: BlockProps) {
  const [params] = useSearchParams();
  const focus = Number(params.get("comment") ?? Number.NaN);
  return (
    <WithCase ui={ui} page={page}>
      {(c) => (
        <Stack gap="sm">
          <Title order={2} size="h4">
            Comments
          </Title>
          <Suspense fallback={<Loading />}>
            <CommentThread code={c.code} {...(Number.isInteger(focus) && { focus })} />
          </Suspense>
        </Stack>
      )}
    </WithCase>
  );
}
