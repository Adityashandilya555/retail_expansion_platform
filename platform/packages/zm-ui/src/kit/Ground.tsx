import { useMantineTheme } from "@mantine/core";
import { createContext, useContext, useMemo, type ComponentPropsWithRef, type CSSProperties } from "react";
import { kitVariables, type KitGround } from "./colours";
import "./kit.css";

const GroundContext = createContext<KitGround | null>(null);

/** What a kit part sits on: it sets the colours of everything of the kit inside it. */
export function Ground({ on = "light", className, style, children, ...rest }: { on?: KitGround } & ComponentPropsWithRef<"div">) {
  const theme = useMantineTheme();
  const colours = useMemo(() => kitVariables(theme, on) as CSSProperties, [theme, on]);
  return (
    <GroundContext value={on}>
      <div className={["zk zk-ground", className].filter(Boolean).join(" ")} data-ground={on} style={{ ...colours, ...style }} {...rest}>
        {children}
      </div>
    </GroundContext>
  );
}

/** The colours of a part placed outside any `Ground` (a button on an existing page): a light ground's. */
export function useOwnColours(): CSSProperties | undefined {
  const theme = useMantineTheme();
  const inside = useContext(GroundContext) !== null;
  return useMemo(() => (inside ? undefined : (kitVariables(theme, "light") as CSSProperties)), [theme, inside]);
}
