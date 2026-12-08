// @zm/ui: the one Z-Matrix look on Mantine (D19 / ADR-001). Apps and blocks import Mantine directly
// for everything else; this package holds the theme, the provider and the extras Mantine lacks.
export { AppFrame, type NavItem } from "./AppFrame";
export { AccentSwatches, AppearanceMenu, accentLabel } from "./AppearanceMenu";
export { AuthCard, SignInForm, notifyError, notifyInfo } from "./SignIn";
export { DataTable, type Column } from "./DataTable";
export { InviteLink } from "./InviteLink";
export { MotionScope, motionOff, prefersReducedMotion, useMotionLevel, useViewTransition } from "./motion";
export { Notice } from "./Notice";
export { Num, formatNum } from "./Num";
export { PageHeader } from "./PageHeader";
export { PresetPicker } from "./PresetPicker";
export { RepairDialog, type RepairPreview } from "./RepairDialog";
export { StageTracker, type Stage, type StageState } from "./StageTracker";
export { StatusPill, type StatusTone } from "./StatusPill";
export {
  ACCENTS,
  DEFAULT_MOTION,
  DEFAULT_PRESET,
  MOTION,
  MOTION_LEVELS,
  PRESETS,
  TONE_COLORS,
  createZmTheme,
  isAccent,
  motionCssVariables,
  presetCssVariables,
  resolveAccent,
  resolvePreset,
  type Accent,
  type MotionLevel,
  type Preset,
  type PresetOverrides,
} from "./theme";
export {
  APPEARANCE_USER_KEY,
  ZmProvider,
  accentStorageKey,
  appearanceScope,
  schemeStorageKey,
  useAppearance,
  type AppearanceChange,
  type ZmClientLook,
} from "./ZmProvider";
export { History as HistoryIcon, Pencil as EditIcon } from "lucide-react";
