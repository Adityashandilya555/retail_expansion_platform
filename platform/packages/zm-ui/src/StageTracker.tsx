import { Group, Text, ThemeIcon, Tooltip, VisuallyHidden } from "@mantine/core";
import { Ban, Check, Circle, CircleDot, SkipForward, X, type LucideIcon } from "lucide-react";
import { createElement } from "react";
import { stageIcon } from "./stageIcons";
import { TONE_COLORS } from "./theme";

export type StageState = "done" | "open" | "queued" | "closed" | "skipped" | "rejected";
/** `short` and `icon` (S3-40): what the stage strip shows; without them, the label and a generic icon. */
export type Stage = { key: string; label: string; state: StageState; short?: string | null; icon?: string | null };

const LOOK: Record<StageState, { icon: LucideIcon; color?: string; variant: "filled" | "light" | "outline" }> = {
  done: { icon: Check, color: TONE_COLORS.success, variant: "filled" },
  open: { icon: CircleDot, variant: "filled" }, // primary = the user's accent
  queued: { icon: Circle, color: TONE_COLORS.neutral, variant: "outline" },
  closed: { icon: X, color: TONE_COLORS.error, variant: "filled" },
  skipped: { icon: SkipForward, color: TONE_COLORS.neutral, variant: "light" }, // a repair or its run_if skipped it
  rejected: { icon: Ban, color: TONE_COLORS.warning, variant: "light" }, // an approval ended only this stage (issue 216)
};

/** A stage's own icon before its name, in the text's colour (S3-40). */
export function StageIcon({ name }: { name: string }) {
  return createElement(stageIcon(name), { size: 14, "aria-hidden": true, style: { verticalAlign: "-2px", marginInlineEnd: 4 } });
}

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
                  {stage.icon && <StageIcon name={stage.icon} />}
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

/**
 * The stages of one case as a horizontal strip (S3-40, the case cards): each stage's own icon in
 * its state's colour, its short name, and its state in text for assistive tech and as a tooltip,
 * so colour never carries the state alone. Wraps onto more lines when it doesn't fit: a scrolling strip
 * would need its own keyboard stop (axe scrollable-region-focusable) and a phone would scroll it sideways.
 */
export function StageStrip({ stages, label = "Stages" }: { stages: Stage[]; label?: string }) {
  return (
    <Group component="ol" aria-label={label} gap="xs" wrap="wrap" m={0} p={0} style={{ listStyle: "none" }}>
      {stages.map((stage) => {
        const look = LOOK[stage.state];
        const Icon = stageIcon(stage.icon);
        return (
          <Group
            component="li"
            key={stage.key}
            gap={4}
            wrap="nowrap"
            title={`${stage.label}: ${stage.state}`}
            aria-current={stage.state === "open" ? "step" : undefined}
            style={{ flexShrink: 0 }}
          >
            <ThemeIcon size="sm" radius="xl" color={look.color} variant={stage.state === "open" ? "filled" : "light"}>
              <Icon size={12} strokeWidth={2} aria-hidden />
            </ThemeIcon>
            <Text span size="xs" fw={stage.state === "open" ? 600 : 400} c={stage.state === "queued" ? "dimmed" : undefined} style={{ whiteSpace: "nowrap" }}>
              {stage.short ?? stage.label}
            </Text>
            <VisuallyHidden>{`: ${stage.state}`}</VisuallyHidden>
          </Group>
        );
      })}
    </Group>
  );
}
