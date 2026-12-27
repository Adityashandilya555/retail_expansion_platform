import { Backdrop, Ground, type BackdropSettings } from "@zm/ui/kit";

/** A page's moving background (`backdrop`), behind everything on it: the size of the window's main part, where it stays
 * while the page scrolls over it, and fading downwards, so the words lower down read on the look's own canvas. */
export default function PageBackdrop({ kind, scene }: { kind: BackdropSettings["kind"]; scene?: BackdropSettings["pattern"] | null }) {
  const fade = "linear-gradient(to bottom, black 20%, transparent 92%)";
  return (
    <Ground
      aria-hidden
      data-testid="page-backdrop"
      style={{
        position: "fixed",
        inset: "var(--app-shell-header-offset, 0px) 0 0 var(--app-shell-navbar-offset, 0px)",
        zIndex: -1,
        border: 0,
        borderRadius: 0,
        background: "none",
        maskImage: fade,
        WebkitMaskImage: fade,
        pointerEvents: "none",
      }}
    >
      <Backdrop kind={kind} pattern={scene ?? undefined} strength="strong" size="large" />
    </Ground>
  );
}
