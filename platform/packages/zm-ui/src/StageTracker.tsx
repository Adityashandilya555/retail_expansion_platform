import { Group, Text, ThemeIcon, Tooltip, VisuallyHidden } from "@mantine/core";
import { Ban, Check, Circle, CircleDot, SkipForward, X, type LucideIcon } from "lucide-react";
import { TONE_COLORS } from "./theme";

export type StageState = "done" | "open" | "queued" | "closed" | "skipped" | "rejected";
export type Stage = { key: string; label: string; state: StageState };

const LOOK: Record<StageState, { icon: LucideIcon; color?: string; variant: "filled" | "light" | "outline" }> = {
  done: { icon: Check, color: TONE_COLORS.success, variant: "filled" },
  open: { icon: CircleDot, variant: "filled" }, // primary = the user's accent
  queued: { icon: Circle, color: TONE_COLORS.neutral, variant: "outline" },
  closed: { icon: X, color: TONE_COLORS.error, variant: "filled" },
  skipped: { icon: SkipForward, color: TONE_COLORS.neutral, variant: "light" }, // a repair or its run_if skipped it
  rejected: { icon: Ban, color: TONE_COLORS.warning, variant: "light" }, // an approval ended only this stage (issue 216)
};

/**
 * The stages of one case, in order (Matrix-bd's stage tracker). Each item reads as "<stage>: <state>"
 * for assistive tech; the compact variant (table rows) shows icons only, with the label in a tooltip.
 */
export function StageTracker({ stages, compact = false, label = "Stages" }: { stages: Stage[]; compact?: boolean; label?: string }) {
  return (
    <Group component="ol" aria-label={label} gap={compact ? 4 : "xs"} wrap={compact ? "nowrap" : "wrap"} m={0} p={0} style={{ listStyle: "none" }}>
      {stages.map((stage) => {
        const look = LOOK[stage.state];
        const Icon = look.icon;
        const badge = (
          <ThemeIcon size={compact ? "xs" : "sm"} radius="xl" color={look.color} variant={look.variant}>
            <Icon size={compact ? 10 : 12} strokeWidth={2} aria-hidden />
          </ThemeIcon>
        );
        return (
          <Group component="li" key={stage.key} gap={6} wrap="nowrap" aria-current={stage.state === "open" ? "step" : undefined}>
            {compact ? (
              <Tooltip label={`${stage.label}: ${stage.state}`} withArrow>
                <span>{badge}</span>
              </Tooltip>
            ) : (
              badge
            )}
            {compact ? (
              <VisuallyHidden>{`${stage.label}: ${stage.state}`}</VisuallyHidden>
            ) : (
              <>
                <Text size="sm" fw={stage.state === "open" ? 600 : 400} c={stage.state === "queued" ? "dimmed" : undefined}>
                  {stage.label}
                </Text>
                <VisuallyHidden>{`: ${stage.state}`}</VisuallyHidden>
              </>
            )}
          </Group>
        );
      })}
    </Group>
  );
}
