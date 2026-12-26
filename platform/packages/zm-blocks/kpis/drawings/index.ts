import { Columns, Funnel, Gauge, Slope, Ticks, Tokens, Trail } from "./amounts";
import { Branch, Catchment, Markets, Radar, Street } from "./places";
import type { Drawing } from "./shared";
import { Calendar, Hourglass, Launch, Steps } from "./time";
import { Desks, FloorPlan, Signing } from "./work";

/** Every drawing a template may name. `wide` ones run across the card's base, the others stand beside the figure. */
export const DRAWINGS = {
  radar: { Drawing: Radar, wide: false },
  branch: { Drawing: Branch, wide: false },
  markets: { Drawing: Markets, wide: false },
  catchment: { Drawing: Catchment, wide: false },
  street: { Drawing: Street, wide: false },
  launch: { Drawing: Launch, wide: false },
  calendar: { Drawing: Calendar, wide: false },
  steps: { Drawing: Steps, wide: false },
  hourglass: { Drawing: Hourglass, wide: false },
  trail: { Drawing: Trail, wide: false },
  tokens: { Drawing: Tokens, wide: false },
  gauge: { Drawing: Gauge, wide: false },
  funnel: { Drawing: Funnel, wide: false },
  floor_plan: { Drawing: FloorPlan, wide: false },
  signing: { Drawing: Signing, wide: false },
  desks: { Drawing: Desks, wide: false },
  columns: { Drawing: Columns, wide: true },
  slope: { Drawing: Slope, wide: true },
  ticks: { Drawing: Ticks, wide: true },
} satisfies Record<string, { Drawing: Drawing; wide: boolean }>;
export type DrawingName = keyof typeof DRAWINGS;
