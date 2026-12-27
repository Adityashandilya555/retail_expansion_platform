import { SimpleGrid, UnstyledButton } from "@mantine/core";
import { BackdropProvider, BACKDROPS, backdropLabel, type BackdropChoice, type BackdropKind } from "./backdrop";
import { Backdrop } from "./kit/Backdrop";
import { Ground } from "./kit/Ground";

// a panel's worth of it, drawn small: at its own size there is room for one square. Lines need more of theirs to show
const drawnAt = (scale: number) => ({ position: "absolute", top: 0, left: 0, width: `${100 / scale}%`, height: `${100 / scale}%`, transform: `scale(${scale})`, transformOrigin: "0 0" }) as const;
const small = (kind: BackdropKind) => drawnAt(kind.endsWith("grid") && kind !== "flickering_grid" ? 0.45 : 0.2);

/** The moving backgrounds as small still pictures, `value` pressed: a person's pick, a client's default in the console. */
export default function BackdropSwatches({ value, onChange }: { value: BackdropChoice; onChange: (choice: BackdropChoice) => void }) {
  return (
    <BackdropProvider value={null}>
      <SimpleGrid cols={4} spacing="xs" role="group" aria-label="Background" maw={232}>
        {(["none", ...BACKDROPS] as const).map((kind) => (
          <UnstyledButton key={kind} aria-label={`Background: ${backdropLabel(kind)}`} title={backdropLabel(kind)} aria-pressed={kind === value} onClick={() => onChange(kind)}>
            <Ground style={{ height: 36, borderRadius: "var(--mantine-radius-sm)", ...(kind === value && { outline: "2px solid var(--mantine-color-text)", outlineOffset: 2 }) }}>
              {kind !== "none" && (
                <div style={small(kind)}>
                  <Backdrop kind={kind} strength={kind === "ripple" ? "soft" : "strong"} size="small" speed="still" />
                </div>
              )}
            </Ground>
          </UnstyledButton>
        ))}
      </SimpleGrid>
    </BackdropProvider>
  );
}
