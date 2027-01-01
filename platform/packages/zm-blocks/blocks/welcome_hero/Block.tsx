import { Badge, Box, Group, Paper, SimpleGrid, Skeleton, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { TONE_COLORS, dateFormat, useAppBackdrop } from "@zm/ui";
import type { BackdropKind, DitherPattern } from "@zm/ui/kit";
import { lazy, Suspense, type CSSProperties } from "react";
import { tasksQuery, useBlocksApi } from "../../src/api";
import { useBrandImage } from "../../src/brand";
import { Failed, flowOf, type KpiTile, type Tile } from "../../src/cases";
import { MetricCard, metricCols, OpensSources, useMetrics } from "../../src/metrics";
import type { BlockProps } from "../../src/registry";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; image?: string; summary?: "tasks" | "none"; tiles?: (Tile | KpiTile)[]; behind?: BackdropKind; pattern?: DitherPattern; ground?: "bold" | "light"; start?: boolean; find?: boolean };

// the design library's moving backgrounds and buttons load only for a hero that asks for one
const Moving = lazy(() => import("./Moving"));
const Find = lazy(() => import("./Find"));
const StartButton = lazy(() => import("../../src/StartButton").then((m) => ({ default: m.StartButton })));

/** "Good morning" before noon, "Good afternoon" before 17:00, else "Good evening" (local time). */
export function greeting(now: Date): string {
  const h = now.getHours();
  if (h < 12) return "Good morning";
  return h < 17 ? "Good afternoon" : "Good evening";
}

/** What waits for the user, from their open tasks. */
export function waiting(n: number): string {
  if (n === 0) return "Nothing is waiting for your sign-off";
  return n === 1 ? "1 task is waiting for you" : `${n} tasks are waiting for you`;
}

// with a brand image: the photo under a scrim dark enough for white text; without: the look's hero
// (theme.ts): its canvas pattern over the accent's light tint, or a look with its own menu colour's
// gradient in the ink that reads on it, so every preset has a hero
const scrim = "linear-gradient(90deg, color-mix(in srgb, var(--mantine-color-black) 72%, transparent), color-mix(in srgb, var(--mantine-color-black) 30%, transparent))";
const backdrop = (src: string | null): CSSProperties =>
  src
    ? { backgroundImage: `${scrim}, url("${encodeURI(src)}")`, backgroundSize: "cover", backgroundPosition: "center", color: "var(--mantine-color-white)" }
    : { backgroundColor: "var(--mantine-primary-color-light)", backgroundImage: "var(--zm-hero-image)", backgroundSize: "var(--zm-hero-size)", color: "var(--zm-hero-ink)" };

/** welcome_hero v1 (S3-40): greets the user by first name, says what waits for them, and shows
 * up to 4 metric cards (kpi_strip's tile kinds) over the client's brand image or the look's pattern. v2: `behind`, a
 * moving background in the pattern's place, and `start`, the flow's "New <case>" button. v3: `find`, a search bar over
 * everything the user may see. With the app's own background behind every page (D19c) it has no panel. */
export function WelcomeHero({ props, ui, page }: BlockProps) {
  const { flow: flowKey, image, summary = "tasks", tiles = [], behind, pattern, ground = "bold", start = false, find = false } = props as Props;
  const flow = flowOf(ui, flowKey);
  const api = useBlocksApi();
  const me = useQuery({
    queryKey: ["app", "me"],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/me");
      if (!data) throw new Error(`GET /app/me answered ${response.status}`);
      return data;
    },
  });
  const tasks = useQuery({ ...tasksQuery(api, "mine"), enabled: summary === "tasks" });
  const { metrics, failed } = useMetrics(ui, page, flowKey, tiles);
  const src = useBrandImage(image);
  const now = new Date();
  const first = me.data?.name.trim().split(/\s+/)[0];
  const date = dateFormat({
    weekday: "long",
    day: "numeric",
    month: "long",
  }).format(now);
  const fetching = me.isFetching || tasks.isFetching;

  let told = null;
  if (summary === "tasks") {
    if (tasks.isError) told = <Failed message="Couldn't load your tasks." onRetry={() => void tasks.refetch()} />;
    else if (tasks.isPending) told = <Skeleton height={18} width={240} />;
    else told = <Text>{waiting(tasks.data.rows.length)}</Text>;
  }

  // the button waits for the hero around it, then for its own code: a form opened before either loads would be lost
  const waits = <Skeleton height={36} width={120} radius="xl" />;
  const open = !!useAppBackdrop() && !src;
  const words = (settled: boolean) => (
    <Stack gap="lg">
      <Group justify="space-between" align="flex-start" gap="sm">
        <Stack gap={4}>
          <Text size="sm">{date}</Text>
          <Title order={2} fz={open ? "clamp(1.75rem, 3.2vw, 2.6rem)" : undefined}>{first ? `${greeting(now)}, ${first}` : greeting(now)}</Title>
          {told}
          {start && flow?.start_form && (
            <Box mt="sm">
              <Suspense fallback={waits}>{settled ? <StartButton flow={flow} /> : waits}</Suspense>
            </Box>
          )}
        </Stack>
        <Badge variant="dot" color={TONE_COLORS.success} size="lg" fw={500} bg="var(--mantine-color-body)">
          {fetching ? "Updating…" : "Updated just now"}
        </Badge>
      </Group>
      {find && flow && <Suspense fallback={<Skeleton height={60} radius="xl" />}>{settled ? <Find flow={flow} flows={ui.flows} /> : <Skeleton height={60} radius="xl" />}</Suspense>}
      {failed ? (
        <Failed message="Couldn't load the figures." onRetry={failed.retry} />
      ) : (
        metrics.length > 0 && (
          <SimpleGrid type="container" cols={metricCols(metrics.length)}>
            {metrics.map((m, i) => (
              <Box key={i} c="var(--mantine-color-text)">
                {flow ? (
                  <OpensSources metric={m} flow={m.flow ?? flow}>
                    <MetricCard metric={m} icon={open} />
                  </OpensSources>
                ) : (
                  <MetricCard metric={m} />
                )}
              </Box>
            ))}
          </SimpleGrid>
        )
      )}
    </Stack>
  );
  const still = (settled: boolean) => (
    <Paper withBorder radius="md" p={{ base: "md", sm: "lg" }} style={backdrop(src)} component="section" aria-label="Welcome">
      {words(settled)}
    </Paper>
  );
  if (open)
    return (
      <Box component="section" aria-label="Welcome" pt="sm" pb="xs">
        {words(true)}
      </Box>
    );
  if (!behind || src) return still(true); // the client's own photo wins
  return (
    <Suspense fallback={still(false)}>
      <Moving kind={behind} pattern={pattern} on={ground}>
        {words(true)}
      </Moving>
    </Suspense>
  );
}
