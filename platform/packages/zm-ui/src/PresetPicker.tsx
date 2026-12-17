import { Box, Group, Paper, Radio, SimpleGrid, Stack, Text } from "@mantine/core";
import { memo, useEffect, type CSSProperties } from "react";
import { loadDisplayFont } from "./fonts";
import { Num } from "./Num";
import { PRESET_DESCRIPTIONS } from "./presetCopy";
import { PRESETS, presetCssVariables, type Accent, type Preset } from "./theme";

const ROWS = [
  { site: "Indiranagar", stage: "Legal" },
  { site: "Koramangala", stage: "Design" },
];

/** A look drawn live on a mini page, not a screenshot: a hero, two cards and a table under that
 * look's own CSS variables in one scheme (its canvas, surface, display font and accent). Everything
 * reads the variables, so it draws in that scheme inside a page in the other. */
function MiniPage({ preset, accent, scheme }: { preset: Preset; accent: Accent; scheme: "light" | "dark" }) {
  const look: CSSProperties = {
    ...(presetCssVariables(preset, accent, scheme) as CSSProperties),
    colorScheme: scheme,
    color: "var(--mantine-color-text)",
    border: "1px solid var(--mantine-color-default-border)",
    borderRadius: "var(--mantine-radius-default)",
    minWidth: 0,
    overflow: "hidden",
  };
  const hovered = scheme === "light" ? "var(--mantine-color-gray-1)" : "var(--mantine-color-dark-5)";
  const line = "1px solid var(--mantine-color-default-border)";
  const page = (
    <>
      <Text size="sm" lh={1.2} truncate style={{ fontFamily: "var(--mantine-font-family-headings)", fontWeight: "var(--mantine-heading-font-weight)" as CSSProperties["fontWeight"] }}>
        Good morning, Priya
      </Text>
      <Group justify="space-between" gap={4} wrap="nowrap">
        <Text size="xs" c="dimmed" truncate>
          3 sites need you
        </Text>
        <Text size="xs" truncate style={{ color: "var(--mantine-color-anchor)" }}>
          View all
        </Text>
      </Group>
      <SimpleGrid cols={2} spacing={6} mt={6}>
        <Paper p={6} style={{ minWidth: 0 }}>
          <Text size="xs" c="dimmed" truncate>
            Open sites
          </Text>
          <Text size="sm" fw={600}>
            <Num value={12} />
          </Text>
        </Paper>
        <Paper p={6} style={{ minWidth: 0 }}>
          <Text size="xs" c="dimmed" truncate>
            Capex
          </Text>
          <Text size="sm" fw={600} truncate>
            <Num value={4250000} currency compact />
          </Text>
        </Paper>
      </SimpleGrid>
      <Paper mt={6} style={{ minWidth: 0 }}>
        {ROWS.map((row, i) => (
          <Group key={row.site} justify="space-between" gap={4} wrap="nowrap" px={6} py={3} style={{ borderTop: i ? line : undefined, background: i ? hovered : undefined }}>
            <Text size="xs" truncate>
              {row.site}
            </Text>
            <Text size="xs" c="dimmed" truncate>
              {row.stage}
            </Text>
          </Group>
        ))}
      </Paper>
      <Box
        component="span"
        mt={6}
        px={8}
        py={2}
        fz="xs"
        fw={600}
        display="inline-block"
        style={{ background: "var(--mantine-primary-color-filled)", color: "var(--mantine-primary-color-contrast)", borderRadius: "var(--mantine-radius-default)" }}
      >
        Approve
      </Box>
    </>
  );
  return (
    <Box className="zm-canvas" p={8} style={look} data-look-preview={scheme}>
      {preset.overrides.menu ? (
        <Group gap={8} wrap="nowrap" align="stretch">
          <MenuStrip />
          <Box miw={0} style={{ flex: 1 }}>
            {page}
          </Box>
        </Group>
      ) : (
        page
      )}
    </Box>
  );
}

/** A look's own menu colour as AppFrame's side menu draws it (looks.css): three items, the current one in the highlight. */
function MenuStrip() {
  return (
    <Stack gap={4} p={5} w={26} style={{ margin: "-8px 0 -8px -8px", flexShrink: 0, background: "var(--zm-menu)" }}>
      {[0, 1, 2].map((i) => (
        <Box key={i} h={4} style={{ borderRadius: 2, background: i ? "var(--zm-menu-link)" : "var(--zm-highlight)", opacity: i ? 0.4 : 1 }} />
      ))}
    </Stack>
  );
}

/** A look in light and dark, side by side where its card has the room. Loads the look's display font (the owner console shows every look).
 * Memoised: a pick re-renders the picker, but only an accent change redraws the 38 mini pages. */
const Preview = memo(function Preview({ preset, accent }: { preset: Preset; accent: Accent }) {
  useEffect(() => void loadDisplayFont(preset.overrides.displayFont), [preset]);
  return (
    <SimpleGrid type="container" cols={{ base: 1, "260px": 2 }} spacing="xs" mt="sm" aria-hidden>
      <MiniPage preset={preset} accent={accent} scheme="light" />
      <MiniPage preset={preset} accent={accent} scheme="dark" />
    </SimpleGrid>
  );
});

/** One card per preset, each a live preview in `accent` (or the preset's own default): the owner
 * console's preset picker and /dev/ui's switcher. */
export function PresetPicker({
  label,
  value,
  onChange,
  accent,
}: {
  label: string;
  value: string;
  onChange: (key: string) => void;
  accent?: Accent | null;
}) {
  return (
    <Radio.Group label={label} value={value} onChange={onChange}>
      <SimpleGrid cols={{ base: 1, sm: 2, xl: 3 }} mt="xs">
        {Object.values(PRESETS).map((preset) => (
          <Radio.Card key={preset.key} value={preset.key} p="md">
            <Group wrap="nowrap" align="flex-start" gap="sm">
              <Radio.Indicator />
              <Stack gap={2}>
                <Text fw={600}>{preset.label}</Text>
                <Text size="sm">{PRESET_DESCRIPTIONS[preset.key]}</Text>
              </Stack>
            </Group>
            <Preview preset={preset} accent={accent ?? preset.defaultAccent} />
          </Radio.Card>
        ))}
      </SimpleGrid>
    </Radio.Group>
  );
}
