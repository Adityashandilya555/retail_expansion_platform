// Owner sign-in (#22): like the client app's session (apps/web/src/session.ts), on /owner/auth.
// The access token lives only in memory; one refresh at a time, so a doubled call can't look
// like a reused refresh token.
import { createApiClient, tokenOwner, type components } from "@zm/api-client";

type TokenOut = components["schemas"]["TokenOut"];
export type OwnerMe = components["schemas"]["OwnerMe"];

let token: string | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;
let inflight: Promise<boolean> | null = null;
// Bumped by drop(): a refresh started before a sign-out must not bring the session back.
let generation = 0;
// Whose token this tab holds (#688): undefined until someone signed in, null for one that can't be read.
// Kept when a renewal is refused, so the next one can't make the tab someone else's either.
let who: string | null | undefined;
let stopped = false; // another person or client signed in on another tab: nothing more is sent
const watchers = new Set<() => void>();

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";
export const api = createApiClient(API_BASE, () => token);

/** A link the API signed as a path on itself (brand assets, S3-39), for an `<img>`. */
export const apiLink = (path: string | null | undefined) => (path ? API_BASE.replace(/\/$/, "") + path : null);

/** A call's data, or an Error with the API's detail. */
export async function must<T>(call: Promise<{ data?: T; error?: { detail?: string | null } }>): Promise<T> {
  const { data, error } = await call;
  if (data === undefined) throw new Error(error?.detail ?? "Request failed");
  return data;
}

function keep(t: TokenOut) {
  token = t.access_token;
  who = tokenOwner(token);
  stopped = false;
  clearTimeout(timer);
  timer = setTimeout(() => void refresh(), Math.max(t.expires_in - 60, 5) * 1000);
}

function drop() {
  generation += 1;
  clearTimeout(timer);
  token = null;
  inflight = null;
}

/** Drops the in-memory session (signing out, and between tests): whoever signs in next is welcome. */
export function forget() {
  drop();
  who = undefined;
  stopped = false;
}

/** Whether someone else signed in on this browser, so this tab has stopped (#688); for useSyncExternalStore. */
export const tabStopped = () => stopped;
export function watchStopped(changed: () => void) {
  watchers.add(changed);
  return () => void watchers.delete(changed);
}

function stop() {
  drop();
  stopped = true;
  watchers.forEach((changed) => changed());
}

api.use({
  onRequest({ schemaPath }) {
    if (stopped && !schemaPath.startsWith("/owner/auth/")) throw new Error("Someone else signed in"); // signing in here still works
  },
});

export const signedIn = () => token !== null;

/** What a refused sign-in says when it isn't about the password: too many attempts, or the server is full. */
const wait = (status: number): string | null =>
  status === 429 ? "Too many attempts. Wait a few minutes and try again." : status === 503 ? "Z-Matrix is busy. Try again in a moment." : null;

export async function signIn(email: string, password: string): Promise<string | null> {
  try {
    const { data, response } = await api.POST("/owner/auth/login", { body: { email, password } });
    if (!data) return wait(response.status) ?? "Wrong email or password.";
    drop(); // a renewal still on its way was for whoever was here before
    keep(data);
    return null;
  } catch {
    return "Can't reach Z-Matrix right now. Check your connection and try again.";
  }
}

export function refresh(): Promise<boolean> {
  if (stopped) return Promise.resolve(false);
  const started = generation;
  inflight ??= (async () => {
    try {
      const { data } = await api.POST("/owner/auth/refresh");
      if (started !== generation) return false; // signed out meanwhile: drop the new token
      if (!data) {
        drop();
        return false;
      }
      const next = tokenOwner(data.access_token);
      if (who !== undefined && (next === null || next !== who)) {
        stop();
        return false;
      }
      keep(data);
      return true;
    } catch {
      return false;
    } finally {
      if (started === generation) inflight = null; // don't clear a newer session's refresh
    }
  })();
  return inflight;
}

export async function signOut() {
  forget();
  try {
    await api.POST("/owner/auth/logout");
  } catch {
    // Offline: the cookie stays until it expires; the token is already gone.
  }
}

export async function loadMe(): Promise<OwnerMe | null> {
  const { data } = await api.GET("/owner/me");
  return data ?? null;
}

/** The signed-in owner, signing in silently from the refresh cookie after a reload; null = signed out. */
export async function currentOwner(): Promise<OwnerMe | null> {
  if (!signedIn()) return (await refresh()) ? loadMe() : null;
  // A stale token (its timed refresh lost to a network blip, say) gets one refresh first.
  return (await loadMe()) ?? ((await refresh()) ? loadMe() : null);
}
