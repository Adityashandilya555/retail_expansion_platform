// The space a client's files take, on its page (issue 752), and a warning once all clients here together have used 80% of
// what our Supabase plan includes: that space is one for the whole organisation, our other environments included.
import { Stack, Text, Title } from "@mantine/core";
import type { components } from "@zm/api-client";
import { Notice, timeText } from "@zm/ui";
import { formatBytes } from "./EngineHistory";

type Reading = components["schemas"]["ClientStorage"];

export function StorageUse({ reading }: { reading: Reading | null | undefined }) {
  const percent = reading?.share == null ? null : Math.round(reading.share * 100);
  return (
    <Stack gap="xs">
      <Title order={2} size="h3">
        Files
      </Title>
      {!reading ? (
        <Text size="sm" c="dimmed">
          Not measured yet: the worker measures each ready client once a day.
        </Text>
      ) : (
        <>
          {reading.warning && reading.included_bytes !== null && (
            <Notice tone="warning" title={`File storage is at ${percent}% of the plan's space`}>
              <Text size="sm">
                {`The clients of this console together use ${formatBytes(reading.all_used_bytes)} of the ${formatBytes(reading.included_bytes)} in our Supabase plan, ${formatBytes(reading.used_bytes)} of it here. Our other environments share that space and aren't counted here: Supabase's usage page has the whole. More is charged for, or refused where the plan has a spend cap: look at the plan before it fills.`}
              </Text>
            </Notice>
          )}
          <Text>{`Files: ${formatBytes(reading.used_bytes)}, +${formatBytes(reading.growth_bytes_30d)} in the last 30 days`}</Text>
          <Text size="sm" c="dimmed">
            {[
              reading.included_bytes === null ? "space in the plan unknown" : `all clients here: ${formatBytes(reading.all_used_bytes)} of ${formatBytes(reading.included_bytes)}`,
              reading.upload_limit_mb === null ? "biggest file unknown" : `biggest file: ${reading.upload_limit_mb} MB`,
              `measured ${timeText(reading.measured_at)}`,
            ].join(" · ")}
          </Text>
        </>
      )}
    </Stack>
  );
}
