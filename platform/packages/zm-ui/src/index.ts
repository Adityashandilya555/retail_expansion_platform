// @zm/ui: the one Z-Matrix look on Mantine (D19 / ADR-001; a preset is a complete look, D19a).
// Apps and blocks import Mantine directly for everything else; this package holds the theme, the
// provider and the extras Mantine lacks.
export { AppFrame, type NavItem } from "./AppFrame";
export { AccentSwatches, AppearanceMenu, BackdropPicker, accentLabel } from "./AppearanceMenu";
export { backdropOf, storedBackdrop, useAppBackdrop, type BackdropChoice, type BackdropPick } from "./backdrop";
export { AuthCard, SignedInElsewhere, SignInForm, notifyError, notifyInfo } from "./SignIn";
export { dayText, timeText } from "./dates";
export { DataTable, sortRows, type Column, type Paging, type Selection, type Sort } from "./DataTable";
export { CaughtUp } from "./illustrations/CaughtUp";
export { CopyCode } from "./CopyCode";
export { InviteLink } from "./InviteLink";
export { BrandImage, BrandMark, FILLER_SEEDS, Monogram, initials, type BrandLook } from "./Monogram";
export { MotionScope, motionOff, prefersReducedMotion, useMotionLevel, useViewTransition } from "./motion";
export { Notice } from "./Notice";
export { Num, formatNum } from "./Num";
export { PageHeader } from "./PageHeader";
export { PresetPicker } from "./PresetPicker";
export { PRESET_DESCRIPTIONS } from "./presetCopy";
export { RepairDialog, type RepairPreview } from "./RepairDialog";
export { CloseCaseDialog, type ClosePreview } from "./CloseCaseDialog";
export { StageIcon, StageTracker, type Stage, type StageState } from "./StageTracker";
export { ICONS, STAGE_ICONS, iconFor, stageIcon } from "./stageIcons";
export { DEFAULT_LOCALE, currencySymbol, dateFormat, getLocale, moneyFormat, numberFormat, setLocale, usesLakh, type Locale } from "./locale";
export { CountPill, StatusPill, type StatusTone } from "./StatusPill";
export {
  ACCENTS,
  BACKGROUNDS,
  DEFAULT_MOTION,
  DEFAULT_PRESET,
  KPI_TONES,
  MOTION,
  MOTION_LEVELS,
  PRESETS,
  SURFACES,
  TONE_COLORS,
  TYPE_SCALE,
  createZmTheme,
  isAccent,
  kpiToneVariables,
  lookSurfaces,
  motionCssVariables,
  presetCssVariables,
  presetMotion,
  presetScheme,
  resolveAccent,
  resolvePreset,
  type Accent,
  type Background,
  type Density,
  type KpiTone,
  type MotionLevel,
  type Preset,
  type PresetOverrides,
  type SchemeDefault,
  type Surface,
} from "./theme";
export { DISPLAY_FONTS, MONO_FONT_STACK, TEXT_FONT_STACK, displayFontStack, loadDisplayFont, type DisplayFontKey } from "./fonts";
export { Workbench } from "./Workbench";
export { Composer } from "./Composer";
export { Tokens } from "./Tokens";
export {
  APPEARANCE_USER_KEY,
  DEFAULT_SCHEME_KEY,
  ZmProvider,
  accentStorageKey,
  appearanceScope,
  backdropStorageKey,
  schemeStorageKey,
  useAppearance,
  type AppearanceChange,
  type ZmClientLook,
  type ZmLookOverride,
} from "./ZmProvider";
export { History as HistoryIcon, Pencil as EditIcon } from "lucide-react";
