import { NativeSelect, SegmentedControl, SimpleGrid, Stack, Text, UnstyledButton } from "@mantine/core";
import { BACKDROP_DEFAULTS, BACKDROP_NAMES, BackdropProvider, BACKDROPS, nameLabel, type BackdropChoice, type BackdropKind, type BackdropPick } from "./backdrop";
import { Backdrop } from "./kit/Backdrop";
import { Ground } from "./kit/Ground";
import { motionOff, useMotionLevel } from "./motion";

// a panel's worth of it, drawn small: at its own size there is room for one square. Lines need more of theirs to show
const drawnAt = (scale: number) => ({ position: "absolute", top: 0, left: 0, width: `${100 / scale}%`, height: `${100 / scale}%`, transform: `scale(${scale})`, transformOrigin: "0 0" }) as const;
const small = (kind: BackdropKind) => drawnAt(kind.endsWith("grid") && kind !== "flickering_grid" ? 0.45 : 0.2);
const options = (names: readonly string[]) => names.map((value) => ({ value, label: nameLabel(value) }));

/** The moving backgrounds as small still pictures, the chosen one pressed, and under them how it is drawn: a person's pick, a
 * client's default in the console. */
export default function BackdropPicker({ value, onChange }: { value: BackdropChoice; onChange: (choice: BackdropChoice) => void }) {
  const pick = value === "none" ? null : value;
  const set = pick && { ...BACKDROP_DEFAULTS, ...pick };
  const change = (part: Partial<BackdropPick>) => pick && onChange({ ...pick, ...part });
  const held = motionOff(useMotionLevel());
  return (
    <Stack gap="xs" maw={232}>
      <BackdropProvider value={null}>
        <SimpleGrid cols={4} spacing="xs" role="group" aria-label="Background">
          {(["none", ...BACKDROPS] as const).map((kind) => {
            const on = kind === (pick?.kind ?? "none");
            return (
              <UnstyledButton key={kind} aria-label={`Background: ${nameLabel(kind)}`} title={nameLabel(kind)} aria-pressed={on} onClick={() => onChange(kind === "none" ? kind : { ...pick, kind })}>
                <Ground style={{ height: 36, borderRadius: "var(--mantine-radius-sm)", ...(on && { outline: "2px solid var(--mantine-color-text)", outlineOffset: 2 }) }}>
                  {kind !== "none" && (
                    <div style={small(kind)}>
                      <Backdrop kind={kind} strength={kind === "ripple" ? "soft" : "strong"} size="small" speed="still" />
                    </div>
                  )}
                </Ground>
              </UnstyledButton>
            );
          })}
        </SimpleGrid>
      </BackdropProvider>
      {set?.kind === "dither" && (
        <NativeSelect size="xs" label="Scene" value={set.scene} data={options(BACKDROP_NAMES.scene)} onChange={(e) => change({ scene: e.currentTarget.value as BackdropPick["scene"] })} />
      )}
      {set &&
        (["speed", "strength", "size"] as const).map((key) => (
          <div key={key}>
            <Text size="xs" fw={500} mb={2}>
              {nameLabel(key)}
            </Text>
            <SegmentedControl aria-label={`Background ${key}`} fullWidth size="xs" value={set[key]} data={options(BACKDROP_NAMES[key])} onChange={(name) => change({ [key]: name })} />
          </div>
        ))}
      {set && held && (
        <Text size="xs" c="dimmed">
          It stands still here: your system or this look asks for less motion.
        </Text>
      )}
    </Stack>
  );
}
