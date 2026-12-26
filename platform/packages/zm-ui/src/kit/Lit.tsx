import type { ComponentPropsWithRef, PointerEvent } from "react";
import { useOwnColours } from "./Ground";

/** A card of the kit: the look's corners and hairline, and a light under the pointer (after Magic UI's Magic Card, MIT). */
export function Lit({ className, style, onPointerMove, children, ...rest }: ComponentPropsWithRef<"article">) {
  const own = useOwnColours();
  const follow = (e: PointerEvent<HTMLElement>) => {
    onPointerMove?.(e);
    const box = e.currentTarget.getBoundingClientRect();
    e.currentTarget.style.setProperty("--x", `${e.clientX - box.left}px`);
    e.currentTarget.style.setProperty("--y", `${e.clientY - box.top}px`);
  };
  return (
    <article className={["zk zk-lit", className].filter(Boolean).join(" ")} style={{ ...own, ...style }} onPointerMove={follow} {...rest}>
      {children}
    </article>
  );
}
