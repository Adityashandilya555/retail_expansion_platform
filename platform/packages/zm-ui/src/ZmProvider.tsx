import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";
import "./focus.css";
import "./looks.css";
import "./motion.css";
import "@fontsource-variable/inter";
import "@fontsource-variable/plus-jakarta-sans";
import "@fontsource-variable/jetbrains-mono";
import { MantineProvider, localStorageColorSchemeManager, type MantineColorScheme } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { backdropOf, BackdropProvider, storedBackdrop, type BackdropChoice, type BackdropPick } from "./backdrop";
import { loadDisplayFont } from "./fonts";
import { MotionProvider } from "./motion";
import { type Accent, type MotionLevel, type Preset, createZmTheme, isAccent, presetMotion, presetScheme, resolveAccent, resolvePreset, zmCssVariablesResolver } from "./theme";

/** The client's look as the API sends it (`/auth/workspace`, `GET /app/ui`): preset key, default accent and background. */
export type ZmClientLook = { theme?: string | null; accent?: string | null; backdrop?: { kind: string } | null };

/** A look tried on for a preview (S3-42): it wins over the client's look, the person's own accent
 * and their scheme while set, and is never stored. */
export type ZmLookOverride = { theme?: string | null; accent?: string | null; scheme?: "light" | "dark" | null };

/**
 * Appearance is stored per person, so people sharing a browser don't inherit each other's
 * choices. Signed out (landing, login) uses the `anon` scope. While someone is signed in,
 * `zm:appearance-user` names their scope; the inline script in each app's index.html reads it
 * before React loads (no flash), and sign-out clears it.
 */
export const APPEARANCE_USER_KEY = "zm:appearance-user";
const ANON = "anon";

export function appearanceScope(userId?: string | null): string {
  return userId ? encodeURIComponent(userId) : ANON;
}

export function accentStorageKey(userId?: string | null): string {
  return `zm:accent:${appearanceScope(userId)}`;
}

export function backdropStorageKey(userId?: string | null): string {
  return `zm:backdrop:${appearanceScope(userId)}`;
}

/** The client look's default scheme (`light`, `dark` or `auto`), kept for the inline script in the
 * client app's index.html: until the person picks a scheme, the next load starts in the look's.
 * One key per origin, not per client, on purpose: the script runs before the workspace is known,
 * and it is only a first-paint hint. If two workspaces share a browser, the next load can start in
 * the last-seen look's scheme for one frame; ZmProvider then applies this client's look and
 * overwrites the key. A person's own pick (`zm:color-scheme:*`) always wins over it (S3-38). */
export const DEFAULT_SCHEME_KEY = "zm:default-scheme";

/** Also built by the inline script in each app's index.html. */
export function schemeStorageKey(userId?: string | null): string {
  return `zm:color-scheme:${appearanceScope(userId)}`;
}

/** One pick in the appearance menu, shaped like the client app's `PUT /app/me/preferences` (#93). */
export type AppearanceChange = { color_scheme?: MantineColorScheme; accent?: Accent; backdrop?: BackdropChoice };

type Appearance = {
  accent: Accent;
  preset: Preset;
  setAccent: (accent: Accent) => void;
  /** What moves behind every page; null: nothing. */
  backdrop: BackdropPick | null;
  setBackdrop: (choice: BackdropChoice) => void;
  onAppearanceChange?: (change: AppearanceChange) => void;
};
const AppearanceContext = createContext<Appearance | null>(null);

function storedPicks(userId?: string | null) {
  try {
    return { userId, accent: localStorage.getItem(accentStorageKey(userId)), backdrop: localStorage.getItem(backdropStorageKey(userId)) };
  } catch {
    return { userId, accent: null, backdrop: null };
  }
}

/** Keeps a pick in this browser. */
function store(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Private mode or blocked storage: the choice lasts for this session only.
  }
}

function hasStoredScheme(userId?: string | null): boolean {
  try {
    return localStorage.getItem(schemeStorageKey(userId)) != null;
  } catch {
    return false;
  }
}

function rememberDefaultScheme(scheme: string): void {
  try {
    localStorage.setItem(DEFAULT_SCHEME_KEY, scheme);
  } catch {
    // Blocked storage: the next load starts from the system scheme until the look arrives.
  }
}

function rememberUser(userId?: string | null): void {
  try {
    if (userId) localStorage.setItem(APPEARANCE_USER_KEY, appearanceScope(userId));
    else localStorage.removeItem(APPEARANCE_USER_KEY);
  } catch {
    // Blocked storage: the next load just starts from the system scheme.
  }
}

export function ZmProvider({
  client,
  userId,
  forceColorScheme,
  env,
  onAppearanceChange,
  motion: motionOverride,
  look,
  children,
}: {
  client?: ZmClientLook;
  /** The signed-in user (from the API); omit when signed out. Scopes the stored appearance. */
  userId?: string | null;
  /** Called on each pick in the appearance menu, e.g. to save it on the server; else it stays in this browser. */
  onAppearanceChange?: (change: AppearanceChange) => void;
  /** For previews and tests; users pick the scheme in the appearance menu. */
  forceColorScheme?: "light" | "dark";
  /** How much the app moves (S3-37). Omit to use the look's own level (S3-38); set it for previews. */
  motion?: MotionLevel;
  /** A preview's look (S3-42), over everything else; omit outside previews. */
  look?: ZmLookOverride;
  env?: "default" | "test";
  children: ReactNode;
}) {
  const preset = useMemo(() => resolvePreset(look?.theme ?? client?.theme), [look?.theme, client?.theme]);
  const [stored, setStored] = useState(() => storedPicks(userId));
  if (stored.userId !== userId) setStored(storedPicks(userId)); // user switched
  const userAccent = stored.accent;
  const colorSchemeManager = useMemo(
    () => localStorageColorSchemeManager({ key: schemeStorageKey(userId) }),
    [userId],
  );

  // a pick made in another tab, or one the server sent (Mantine does the same for the scheme)
  useEffect(() => {
    const changed = (e: StorageEvent) => {
      if (e.key === accentStorageKey(userId) || e.key === backdropStorageKey(userId)) setStored(storedPicks(userId));
    };
    window.addEventListener("storage", changed);
    return () => window.removeEventListener("storage", changed);
  }, [userId]);
  useEffect(() => rememberUser(userId), [userId]);
  // only the look's own display font reaches the browser (S3-38)
  useEffect(() => void loadDisplayFont(preset.overrides.displayFont), [preset]);
  const defaultScheme = presetScheme(preset);
  // Mantine reads the default scheme only when it mounts, so a look that arrives (or changes) with
  // another default needs a remount to start in it. Only while the person hasn't picked a scheme:
  // their pick wins anyway, and a remount would lose unsaved input (a ui refetch on window focus).
  // Kept in state so a pick made later never changes the key by itself.
  const [keyedScheme, setKeyedScheme] = useState(defaultScheme);
  if (keyedScheme !== defaultScheme && !hasStoredScheme(userId)) setKeyedScheme(defaultScheme);
  useEffect(() => {
    if (client?.theme && !look?.theme) rememberDefaultScheme(defaultScheme); // a preview's look is never kept
  }, [client?.theme, look?.theme, defaultScheme]);
  const accent = resolveAccent({ user: look?.accent ?? userAccent, client: client?.accent, preset });
  const motion = motionOverride ?? presetMotion(preset);

  useEffect(() => {
    for (const id of [userAccent, client?.accent]) {
      if (id && !isAccent(id)) console.warn(`[zm-ui] unknown accent "${id}", using "${accent}"`);
    }
  }, [userAccent, client?.accent, accent]);

  const setAccent = useCallback(
    (next: Accent) => {
      setStored((was) => ({ ...was, accent: next }));
      store(accentStorageKey(userId), next);
    },
    [userId],
  );
  const setBackdrop = useCallback(
    (next: BackdropChoice) => {
      const backdrop = JSON.stringify(next);
      setStored((was) => ({ ...was, backdrop }));
      store(backdropStorageKey(userId), backdrop);
    },
    [userId],
  );
  const backdrop = useMemo(() => {
    const choice = storedBackdrop(stored.backdrop) ?? backdropOf(client?.backdrop);
    return choice === "none" ? null : choice;
  }, [stored.backdrop, client?.backdrop]);

  const theme = useMemo(() => createZmTheme({ preset, accent, motion }), [preset, accent, motion]);
  const appearance = useMemo(
    () => ({ accent, preset, setAccent, backdrop, setBackdrop, onAppearanceChange }),
    [accent, preset, setAccent, backdrop, setBackdrop, onAppearanceChange],
  );

  return (
    <MantineProvider
      key={`${appearanceScope(userId)}:${keyedScheme}`}
      theme={theme}
      cssVariablesResolver={zmCssVariablesResolver}
      colorSchemeManager={colorSchemeManager}
      defaultColorScheme={defaultScheme}
      forceColorScheme={look?.scheme ?? forceColorScheme}
      env={env}
    >
      <Notifications />
      <MotionProvider value={motion}>
        <AppearanceContext.Provider value={appearance}>
          <BackdropProvider value={backdrop}>{children}</BackdropProvider>
        </AppearanceContext.Provider>
      </MotionProvider>
    </MantineProvider>
  );
}

export function useAppearance(): Appearance {
  const appearance = useContext(AppearanceContext);
  if (!appearance) throw new Error("useAppearance must be used inside <ZmProvider>");
  return appearance;
}
