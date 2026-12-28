import {
  ActionIcon,
  CheckIcon,
  ColorSwatch,
  Group,
  Popover,
  SegmentedControl,
  Skeleton,
  Stack,
  Text,
  useMantineColorScheme,
  useMantineTheme,
  type MantineColorScheme,
} from "@mantine/core";
import { Palette } from "lucide-react";
import { lazy, Suspense } from "react";
import { nameLabel } from "./backdrop";
import { ACCENTS, type Accent } from "./theme";
import { useAppearance } from "./ZmProvider";

// their pictures are drawn by the design library: loaded when they are first shown
export const BackdropPicker = lazy(() => import("./BackdropPicker"));

const SCHEMES: { label: string; value: MantineColorScheme }[] = [
  { label: "Light", value: "light" },
  { label: "Dark", value: "dark" },
  { label: "Auto", value: "auto" },
];

export const accentLabel = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

/** The curated accents as swatches, `value` pressed: a user's pick here, a client's default in the console. */
export function AccentSwatches({ value, onChange }: { value: Accent; onChange: (accent: Accent) => void }) {
  const theme = useMantineTheme();
  return (
    <Group gap="xs" role="group" aria-label="Accent">
      {ACCENTS.map((option) => (
        <ColorSwatch
          key={option}
          component="button"
          type="button"
          color={theme.colors[option]?.[6] ?? ""}
          size={26}
          aria-label={`Accent: ${accentLabel(option)}`}
          aria-pressed={option === value}
          onClick={() => onChange(option)}
        >
          {option === value && <CheckIcon size={12} color="var(--mantine-color-white)" />}
        </ColorSwatch>
      ))}
    </Group>
  );
}

/** The only appearance choices users have (D19, D19c): colour scheme, accent and the background behind every page. */
export function AppearanceMenu() {
  const { colorScheme, setColorScheme } = useMantineColorScheme();
  const { accent, setAccent, backdrop, setBackdrop, onAppearanceChange } = useAppearance();

  return (
    <Popover position="bottom-end" shadow="md" width={232}>
      <Popover.Target>
        <ActionIcon variant="subtle" color="gray" size="lg" aria-label="Appearance">
          <Palette size={18} strokeWidth={1.5} aria-hidden />
        </ActionIcon>
      </Popover.Target>
      <Popover.Dropdown mah="calc(100dvh - 80px)" style={{ overflowY: "auto" }}>
        <Stack gap="sm">
          <Text size="sm" fw={600}>
            Colour scheme
          </Text>
          <SegmentedControl
            aria-label="Colour scheme"
            fullWidth
            size="xs"
            value={colorScheme}
            onChange={(value) => {
              const scheme = value as MantineColorScheme;
              setColorScheme(scheme);
              onAppearanceChange?.({ color_scheme: scheme });
            }}
            data={SCHEMES}
          />
          <Text size="sm" fw={600}>
            Accent
          </Text>
          <AccentSwatches
            value={accent}
            onChange={(option) => {
              setAccent(option);
              onAppearanceChange?.({ accent: option });
            }}
          />
          <Text size="sm" fw={600}>
            Background{" "}
            <Text span size="xs" c="dimmed" fw={400}>
              {nameLabel(backdrop?.kind ?? "none")}
            </Text>
          </Text>
          <Suspense fallback={<Skeleton height={82} />}>
            <BackdropPicker
              value={backdrop ?? "none"}
              onChange={(option) => {
                setBackdrop(option);
                onAppearanceChange?.({ backdrop: option });
              }}
            />
          </Suspense>
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}
