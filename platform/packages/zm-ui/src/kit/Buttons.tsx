// The kit's buttons, on Mantine's own Button (its focus ring, loading and polymorphism stay). Their motion follows Magic
// UI's shimmer, interactive hover, ripple and animated subscribe buttons (MIT), redrawn in CSS on the look's colours.
import { ActionIcon, Button, createPolymorphicComponent, type ActionIconProps, type ButtonProps } from "@mantine/core";
import { ArrowRight, Check } from "lucide-react";
import { useState, type ComponentPropsWithRef, type PointerEvent } from "react";
import { motionOff, useMotionLevel } from "../motion";
import { Beam, useRounds } from "./Beam";
import { useOwnColours } from "./Ground";

/** `main`: the one thing to do here, at most one per view. `go`: opens something. `soft`: any other action. `line`: beside
 * a main one, to step back. `bare`: the least of a row. */
export const BUTTON_KINDS = ["main", "go", "soft", "line", "bare"] as const;
export type ButtonKind = (typeof BUTTON_KINDS)[number];

type Own = {
  kind?: ButtonKind;
  size?: "sm" | "md";
  /** `busy` while its request runs, then `done` with `doneLabel` for as long as the page likes. */
  state?: "idle" | "busy" | "done";
  doneLabel?: string;
};
export type KitButtonProps = Own & Omit<ButtonProps, "variant" | "color" | "radius" | "size" | "loading" | "vars" | "gradient" | "autoContrast">;

type Drop = { id: number; x: number; y: number };

export const KitButton = createPolymorphicComponent<"button", KitButtonProps>(
  ({ kind = "soft", size = "md", state = "idle", doneLabel = "Done", className, style, children, onPointerDown, onPointerEnter, ...rest }: KitButtonProps & Omit<ComponentPropsWithRef<"button">, "style">) => {
    const level = useMotionLevel();
    const own = useOwnColours();
    const [drop, setDrop] = useState<Drop | null>(null);
    const { ref, run, again } = useRounds<HTMLSpanElement>(kind === "main");
    const press = (e: PointerEvent<HTMLButtonElement>) => {
      onPointerDown?.(e);
      if (motionOff(level)) return;
      const box = e.currentTarget.getBoundingClientRect();
      setDrop({ id: e.timeStamp, x: e.clientX - box.left, y: e.clientY - box.top });
    };
    return (
      <Button
        className={["zk zk-btn", className].filter(Boolean).join(" ")}
        data-kind={kind}
        data-state={state}
        size={size === "sm" ? "xs" : "sm"}
        radius="xl"
        variant="default"
        loading={state === "busy"}
        style={[own, style]}
        onPointerDown={press}
        onPointerEnter={(e: PointerEvent<HTMLButtonElement>) => {
          onPointerEnter?.(e);
          if (kind === "main" && e.pointerType !== "touch") again();
        }}
        {...rest}
      >
        <span ref={ref} className="zk-btn-in">
          {kind === "go" && <i className="zk-go-dot" aria-hidden />}
          <span className="zk-btn-label" aria-hidden={state === "done" || undefined}>
            {children}
          </span>
          {kind === "go" && (
            <span className="zk-go-over" aria-hidden>
              {children}
              <ArrowRight size={15} strokeWidth={2} />
            </span>
          )}
          {state === "done" && (
            <span className="zk-btn-done">
              <Check size={15} strokeWidth={2.4} aria-hidden />
              {doneLabel}
            </span>
          )}
        </span>
        {kind === "main" && <Beam run={run} />}
        {drop && <span key={drop.id} className="zk-drop" style={{ left: drop.x, top: drop.y }} onAnimationEnd={() => setDrop(null)} aria-hidden />}
      </Button>
    );
  },
);

/** A round button with only an icon: `aria-label` says what it does. */
export const KitIconButton = createPolymorphicComponent<"button", Omit<ActionIconProps, "variant" | "color" | "radius"> & { "aria-label": string }>(
  ({ className, style, ...rest }: Omit<ActionIconProps, "variant" | "color" | "radius"> & { "aria-label": string }) => {
    const own = useOwnColours();
    return <ActionIcon className={["zk zk-icon", className].filter(Boolean).join(" ")} size={34} radius="xl" variant="transparent" style={[own, style]} {...rest} />;
  },
);
