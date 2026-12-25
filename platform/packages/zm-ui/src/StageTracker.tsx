import { Box, Group, Text, ThemeIcon, Tooltip, VisuallyHidden } from "@mantine/core";
import { Ban, Check, Circle, CircleDot, SkipForward, X, type LucideIcon } from "lucide-react";
import { createElement } from "react";
import { stageIcon } from "./stageIcons";
import { TONE_COLORS } from "./theme";

export type StageState = "done" | "open" | "queued" | "closed" | "skipped" | "rejected";
/** `short` and `icon` (S3-40): what the tracker shows; without them, the label and its state's icon. `note`: a line
 * under the name, e.g. what the stage waits for (issue 549); the compact bar leaves it out. */
export type Stage = { key: string; label: string; state: StageState; short?: string | null; icon?: string | null; note?: string };

const LOOK: Record<StageState, { icon: LucideIcon; color?: string; variant: "filled" | "light" }> = {
  done: { icon: Check, color: TONE_COLORS.success, variant: "filled" },
  open: { icon: CircleDot, variant: "filled" }, // primary = the user's accent
  queued: { icon: Circle, color: TONE_COLORS.neutral, variant: "light" },
  closed: { icon: X, color: TONE_COLORS.error, variant: "filled" },
  skipped: { icon: SkipForward, color: TONE_COLORS.neutral, variant: "light" }, // a repair or its run_if skipped it
  rejected: { icon: Ban, color: TONE_COLORS.error, variant: "filled" }, // it ended only this stage (issue 216) or the whole case (issue 552)
};

/** A stage's own icon before its name, in the text's colour (S3-40). */
export function StageIcon({ name }: { name: string }) {
  return createElement(stageIcon(name), { size: 14, "aria-hidden": true, style: { verticalAlign: "-2px", marginInlineEnd: 4 } });
}

// drawn in the text shades (6 in light, 4 in dark): a button's dark shade 8 would sink into the page
const barColor = ({ state }: Stage) =>
  state === "queued" || state === "skipped"
    ? "var(--mantine-color-default-border)"
    : LOOK[state].color
      ? `var(--mantine-color-${LOOK[state].color}-text)`
      : "var(--mantine-color-anchor)";

/**
 * The stages of one case, in order, as a progress bar with a part per stage (Matrix-bd's stage tracker).
 * Under each part, its name in equal columns that stay lined up when they wrap; the compact variant (table
 * rows, case cards) is the bar alone, with the names in tooltips. Each item reads as "<stage>: <state>" for
 * assistive tech, and the stage a case is at is wider in the bar, so colour never carries the state alone.
 */
export function StageTracker({ stages, compact = false, label = "Stages" }: { stages: Stage[]; compact?: boolean; label?: string }) {
  if (compact)
    return (
      <Group component="ol" aria-label={label} gap={3} wrap="nowrap" m={0} p={0} style={{ listStyle: "none" }}>
        {stages.map((stage) => (
          <Tooltip key={stage.key} label={`${stage.label}: ${stage.state}`} withArrow>
            {/* the padding makes the thin bar easy to point at */}
            <Box component="li" py={4} flex={stage.state === "open" ? "2 1 0" : "1 1 0"} aria-current={stage.state === "open" ? "step" : undefined}>
              <Box h={6} bg={barColor(stage)} style={{ borderRadius: 3 }} />
              <VisuallyHidden>{`${stage.label}: ${stage.state}`}</VisuallyHidden>
            </Box>
          </Tooltip>
        ))}
      </Group>
    );
  return (
    <Box
      component="ol"
      aria-label={label}
      m={0}
      p={0}
      w="100%"
      style={{ listStyle: "none", display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(5.75rem, 1fr))", gap: "var(--mantine-spacing-sm) var(--mantine-spacing-xs)" }}
    >
      {stages.map((stage) => {
        const look = LOOK[stage.state];
        // a finished stage shows its tick; one still to finish, its own icon
        const Icon = stage.icon && (stage.state === "open" || stage.state === "queued") ? stageIcon(stage.icon) : look.icon;
        return (
          <Box component="li" key={stage.key} title={`${stage.label}: ${stage.state}`} aria-current={stage.state === "open" ? "step" : undefined}>
            <Box h={4} mb={6} bg={barColor(stage)} style={{ borderRadius: 2 }} />
            <Group gap={6} wrap="nowrap" align="flex-start">
              <ThemeIcon size={18} radius="xl" color={look.color} variant={look.variant}>
                <Icon size={11} strokeWidth={2} aria-hidden />
              </ThemeIcon>
              <Text size="xs" lh="18px" fw={stage.state === "open" ? 600 : 400} c={stage.state === "queued" ? "dimmed" : undefined}>
                {stage.short ?? stage.label}
                <VisuallyHidden>{`: ${stage.state}`}</VisuallyHidden>
              </Text>
            </Group>
            {stage.note && (
              <Text size="xs" c="dimmed" mt={2}>
                {stage.note}
              </Text>
            )}
          </Box>
        );
      })}
    </Box>
  );
}
