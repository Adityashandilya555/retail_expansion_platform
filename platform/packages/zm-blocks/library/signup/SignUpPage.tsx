// Retail Expansion's own sign-up page (`@zm/blocks/signup`): the form over the brands we work with, beside our logo with the
// technologies we use in orbit. Both lists come from the owner console (`GET /signup-page`). Light or dark as the person's scheme. It draws and checks; its caller makes the account (none
// does yet: people join by invite, docs/PRODUCT.md). The circles follow Magic UI's orbiting circles (MIT), redrawn in CSS.
import { Anchor, PasswordInput, TextInput, VisuallyHidden } from "@mantine/core";
import { motionOff, useMotionLevel } from "@zm/ui";
import { BRAND, Ground, KitButton } from "@zm/ui/kit";
import { useEffect, useState, type CSSProperties } from "react";
import { Mark, Name } from "./Mark";
import { Weave } from "./Weave";
import "./signup.css";

const vars = (values: Record<`--${string}`, string | number>) => values as CSSProperties;

/** A company or a technology and its logo: a square one fills its place, any other fits inside it. */
export type Logo = { name: string; logo: string };

/** Badges on a big wheel, of which only the top shows: they ride over it and grow on their way up. There are always as
 * many, however many brands: each takes the next brand's logo as it passes the bottom, out of sight. */
const BADGES = 18;
function Badge({ at, of }: { at: number; of: Logo[] }) {
  const [laps, setLaps] = useState(0);
  // its turn in the row coming over the top: 0 is there now, 1 is next, and the ones below 0 have been
  const turn = (at < BADGES / 2 ? -at : BADGES - at) + laps * BADGES;
  return (
    <li style={vars({ "--i": (at + BADGES / 2) % BADGES })} onAnimationIteration={(e) => e.target === e.currentTarget && setLaps((n) => n + 1)}>
      <img src={of[((turn % of.length) + of.length) % of.length]?.logo} alt="" />
    </li>
  );
}
function Brands({ of }: { of: Logo[] }) {
  return (
    <div className="su-brands">
      <ul aria-hidden style={vars({ "--n": BADGES })}>
        {Array.from({ length: BADGES }, (_, at) => (
          <Badge key={at} at={at} of={of} />
        ))}
      </ul>
      <p>
        Brands we work with
        <VisuallyHidden>: {of.map((b) => b.name).join(", ")}</VisuallyHidden>
      </p>
    </div>
  );
}

/** The technologies on two circles around the mark, the inner one going back: two on the outer one for each on the inner,
 * so both are as full. The `active` one grows, with its name and four squares turning round it. */
function Orbit({ of, active, onPoint }: { of: Logo[]; active?: string; onPoint: (name: string | null) => void }) {
  const outer = Math.ceil((of.length * 2) / 3);
  return [of.slice(0, outer), of.slice(outer)].map((ring, inner) => (
    <div key={inner} className="su-ring" data-inner={inner === 1 || undefined} style={vars({ "--n": ring.length })}>
      {ring.map(({ name, logo }, i) => (
        <div key={name} className="su-stop" style={vars({ "--i": i })} data-active={name === active || undefined}>
          <span className="su-corners">
            <i />
            <i />
            <i />
            <i />
          </span>
          <span className="su-tile" onPointerEnter={() => onPoint(name)} onPointerLeave={() => onPoint(null)}>
            <img src={logo} alt="" />
          </span>
          <span className="su-label">{name}</span>
        </div>
      ))}
    </div>
  ));
}

const { tile, deep, warm, cool, page } = BRAND;
const COLOURS = vars({
  "--su-tile": tile,
  "--su-deep": deep,
  "--su-act": warm[1],
  "--su-spark": warm[0],
  "--su-ribbon": [...warm, cool[2], cool[1], cool[0], cool[1], cool[2], warm[1], warm[0]].join(", "),
  ...Object.fromEntries(Object.entries(page).map(([name, [light, dark]]) => [`--su-${name}`, `light-dark(${light}, ${dark})`])),
});
/** The button in the ribbon's pink, whatever the look's own colour. */
const ACT = vars({ "--zk-act": warm[1], "--zk-act-ink": tile });
/** The API's own rule (zm_api/auth.py). */
const PASSWORD_LEAST = 12;

export type SignUpPageProps = {
  /** Shown on the hill under the form; none, no hill. */
  brands?: Logo[];
  /** In orbit round our logo; none, no orbit. The API keeps at most 24. */
  technologies?: Logo[];
  /** `busy` while the account is made, then `done`. */
  state?: "idle" | "busy" | "done";
  onSignUp: (values: { email: string; password: string }) => void;
  onSignIn: () => void;
};
export function SignUpPage({ brands = [], technologies = [], state = "idle", onSignUp, onSignIn }: SignUpPageProps) {
  const still = motionOff(useMotionLevel());
  const [turn, setTurn] = useState(0);
  const [pointed, setPointed] = useState<string | null>(null);
  // five on at a time, so the next one is across the circle; another step when five would only ever reach some of them
  const next = technologies[(turn * (technologies.length % 5 ? 5 : 7)) % technologies.length];
  useEffect(() => {
    if (still) return;
    const timer = setInterval(() => setTurn((n) => n + 1), 2600);
    return () => clearInterval(timer);
  }, [still]);
  return (
    <main className="su" style={COLOURS} data-still={still || undefined}>
      <section className="su-form">
        <Ground className="su-column" style={ACT}>
          <header>
            <span className="su-badge">
              <Mark />
            </span>
            <h1>Create your account</h1>
            <p>
              Already have one?{" "}
              <Anchor component="button" type="button" inherit underline="always" c="var(--mantine-color-text)" fw={600} onClick={onSignIn}>
                Sign in
              </Anchor>
            </p>
          </header>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const said = new FormData(e.currentTarget);
              onSignUp({ email: String(said.get("email")).trim(), password: String(said.get("password")) });
            }}
          >
            <TextInput size="md" label="Work email" name="email" type="email" autoComplete="username" placeholder="you@company.com" required withAsterisk={false} />
            <PasswordInput size="md" label="Password" name="password" autoComplete="new-password" placeholder={`At least ${PASSWORD_LEAST} characters`} minLength={PASSWORD_LEAST} required withAsterisk={false} />
            <KitButton kind="main" type="submit" fullWidth state={state} doneLabel="Account created">
              Sign up
            </KitButton>
          </form>
        </Ground>
        {brands.length > 0 && <Brands of={brands} />}
      </section>
      <section className="su-panel">
        <div className="su-stage" aria-hidden>
          <Weave still={still} />
          <span className="su-core">
            <Mark />
          </span>
          {technologies.length > 0 && <Orbit of={technologies} active={pointed ?? next?.name} onPoint={setPointed} />}
        </div>
        <Name />
      </section>
    </main>
  );
}
