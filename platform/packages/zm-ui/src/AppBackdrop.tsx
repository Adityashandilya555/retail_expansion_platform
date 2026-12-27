import { BACKDROP_DEFAULTS, BackdropProvider, type BackdropPick } from "./backdrop";
import { Backdrop } from "./kit/Backdrop";
import { Ground } from "./kit/Ground";

const FADE = "linear-gradient(to bottom, black 20%, transparent 92%)";

/** The app's moving background: the size of the window's main part, where it stays while the page scrolls over it, and
 * fading downwards, so the words lower down read on the look's own canvas. */
export default function AppBackdrop(pick: BackdropPick) {
  const { scene, ...set } = { ...BACKDROP_DEFAULTS, ...pick };
  return (
    <Ground
      aria-hidden
      data-testid="app-backdrop"
      style={{
        position: "fixed",
        inset: "var(--app-shell-header-offset, 0px) 0 0 var(--app-shell-navbar-offset, 0px)",
        zIndex: -1,
        border: 0,
        borderRadius: 0,
        background: "none",
        maskImage: FADE,
        WebkitMaskImage: FADE,
        pointerEvents: "none",
      }}
    >
      <BackdropProvider value={null}>
        <Backdrop {...set} pattern={scene} />
      </BackdropProvider>
    </Ground>
  );
}
