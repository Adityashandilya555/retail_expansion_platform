// Owner sign-in (#22): like the client app's session (apps/web/src/session.ts), on /owner/auth.
// The access token lives only in memory; one refresh at a time, so a doubled call can't look
// like a reused refresh token.
import { createApiClient, type components } from "@zm/api-client";

type TokenOut = components["schemas"]["TokenOut"];
export type OwnerMe = components["schemas"]["OwnerMe"];

let token: string | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;
let inflight: Promise<boolean> | null = null;
// Bumped by forget(): a refresh started before a sign-out must not bring the session back.
let generation = 0;
const BUSY_RETRY_MS = 15_000;
let busy = false; // the last renewal got a 503: it says nothing about the session (#749)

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
  clearTimeout(timer);
  timer = setTimeout(() => void refresh(), Math.max(t.expires_in - 60, 5) * 1000);
}

export function forget() {
  generation += 1;
  clearTimeout(timer);
  token = null;
  inflight = null;
}

export const signedIn = () => token !== null;

/** What a refused sign-in says when it isn't about the password: too many attempts, or the server is full. */
const wait = (status: number): string | null =>
  status === 429 ? "Too many attempts. Wait a few minutes and try again." : status === 503 ? "Z-Matrix is busy. Try again in a moment." : null;

export async function signIn(email: string, password: string): Promise<string | null> {
  try {
    const { data, response } = await api.POST("/owner/auth/login", { body: { email, password } });
    if (!data) return wait(response.status) ?? "Wrong email or password.";
    keep(data);
    return null;
  } catch {
    return "Can't reach Z-Matrix right now. Check your connection and try again.";
  }
}

/** A new password, and the session that comes with it; an error's words, or null. */
async function renew(call: Promise<{ data?: TokenOut; error?: { detail?: string | null }; response: Response }>): Promise<string | null> {
  try {
    const { data, error, response } = await call;
    if (!data) return wait(response.status) ?? error?.detail ?? "Couldn't set the password. Try again.";
    generation += 1; // a refresh under way holds a cookie that no longer counts
    inflight = null;
    keep(data);
    return null;
  } catch {
    return "Can't reach Z-Matrix right now. Check your connection and try again.";
  }
}

export const changePassword = (current: string, password: string) => renew(api.POST("/owner/me/password", { body: { current, password } }));
export const takeLink = (token: string, password: string) => renew(api.POST("/owner/auth/link", { body: { token, password } }));

export function refresh(): Promise<boolean> {
  const started = generation;
  inflight ??= (async () => {
    busy = false;
    try {
      const { data, response } = await api.POST("/owner/auth/refresh");
      if (started !== generation) return false; // signed out meanwhile: drop the new token
      busy = response.status === 503;
      if (data) keep(data);
      else if (!busy) forget();
      else if (token) {
        clearTimeout(timer);
        timer = setTimeout(() => void refresh(), BUSY_RETRY_MS);
      }
      return data !== undefined;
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
  const { data, response } = await api.GET("/owner/me");
  if (response.status === 503) throw new Error("GET /owner/me answered 503"); // busy, not signed out
  return data ?? null;
}

/** The signed-in owner, signing in silently from the refresh cookie after a reload; null = signed out. */
export async function currentOwner(): Promise<OwnerMe | null> {
  // A stale token (its timed refresh lost to a network blip, say) gets one refresh first.
  const owner = signedIn() ? await loadMe() : null;
  if (owner) return owner;
  if (await refresh()) return loadMe();
  if (busy) throw new Error("POST /owner/auth/refresh answered 503"); // Retry, not the sign-in page
  return null;
}
