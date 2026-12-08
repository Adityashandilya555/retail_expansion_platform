// Engine history size on the client page (S3-60): the worker's newest reading of the client's
// Operaton history, and a warning once 70% of the project's disk is used (the disk's own used bytes
// when Supabase gives them, which count WAL and everything else on it; else the database alone).
import { Stack, Text, Title } from "@mantine/core";
import type { components } from "@zm/api-client";
import { Notice } from "@zm/ui";

type EngineHistoryReading = components["schemas"]["EngineHistory"];

const UNITS = ["bytes", "KB", "MB", "GB", "TB"];

/** 1288490188 → "1.2 GB"; 83886080 → "80 MB" (1024-based, as Supabase shows disk sizes). */
export function formatBytes(bytes: number): string {
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const shown = unit === 0 || value >= 100 ? Math.round(value).toString() : Number(value.toFixed(1)).toString();
  return `${shown} ${UNITS[unit]}`;
}

export function EngineHistory({ clientName, reading }: { clientName: string; reading: EngineHistoryReading | null | undefined }) {
  if (!reading) {
    return (
      <Stack gap="xs">
        <Title order={2} size="h3">
          Engine history
        </Title>
        <Text size="sm" c="dimmed">
          Not measured yet: the worker measures each ready client once a day.
        </Text>
      </Stack>
    );
  }
  const growth = reading.growth_bytes_30d === null ? "growth not known yet" : `+${formatBytes(reading.growth_bytes_30d)}/month`;
  const percent = reading.disk_share === null ? null : Math.round(reading.disk_share * 100);
  return (
    <Stack gap="xs">
      <Title order={2} size="h3">
        Engine history
      </Title>
      {reading.disk_warning && percent !== null && reading.disk_bytes !== null && (
        <Notice tone="warning" title={`${clientName} is at ${percent}% of its disk`}>
          <Text size="sm">
            {reading.disk_used_bytes !== null
              ? `Its ${formatBytes(reading.disk_bytes)} disk is ${percent}% full (the database, its WAL and everything else on it).`
              : `Its database alone fills ${percent}% of the project's ${formatBytes(reading.disk_bytes)} disk.`}{" "}
            Plan more disk or a retention decision before it fills.
          </Text>
        </Notice>
      )}
      <Text>
        Engine history: {formatBytes(reading.history_bytes)}, {growth}
      </Text>
      <Text size="sm" c="dimmed">
        Operaton schema {formatBytes(reading.operaton_bytes)} · database {formatBytes(reading.database_bytes)}
        {reading.disk_bytes !== null && percent !== null ? ` · ${percent}% of a ${formatBytes(reading.disk_bytes)} disk` : " · disk size unknown"}
        {" · measured "}
        {new Date(reading.measured_at).toLocaleString()}
      </Text>
      {reading.largest.length > 0 && (
        <Text size="sm" c="dimmed">
          Largest: {reading.largest.map((t) => `${t.name} ${formatBytes(t.bytes)}`).join(", ")}
        </Text>
      )}
    </Stack>
  );
}
