import { Stack, Title } from "@mantine/core";
import { CommentThread } from "../../src/CommentThread";
import { WithCase } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

/** case_comments v1 (S3-52): the whole thread of the case, case and task comments together. */
export function CaseComments({ ui, page }: BlockProps) {
  return (
    <WithCase ui={ui} page={page}>
      {(c) => (
        <Stack gap="sm">
          <Title order={2} size="h4">
            Comments
          </Title>
          <CommentThread code={c.code} />
        </Stack>
      )}
    </WithCase>
  );
}
