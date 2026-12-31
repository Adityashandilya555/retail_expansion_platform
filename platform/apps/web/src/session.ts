// Client sign-in (#22): the access token lives only in memory; the refresh token is an httpOnly
// cookie the API sets on /auth. One refresh at a time: two with the same cookie would look like a
// reused token, and the API would revoke the whole session.
import { createApiClient, tokenOwner, type components } from "@zm/api-client";
import type { BrandLook, ZmLookOverride } from "@zm/ui";
import { setSentryTag } from "@zm/ui/sentry";

type TokenOut = components["schemas"]["TokenOut"];
export type Me = components["schemas"]["Me"];
export type AppUi = components["schemas"]["AppUi"];
/** The workspace behind the code, with the client's look for the sign-in page. */
export type Workspace = components["schemas"]["WorkspaceOut"] & { code: string };
export type Outcome<T> = { ok: true; value: T } | { ok: false; message: string };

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
let previewAsk: PreviewAsk = {}; // the preview studio's switches (S3-42)

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";
export const api = createApiClient(API_BASE, () => token);
/** `/app/mcp` on the API, absolute even when VITE_API_BASE_URL is a path (a Vercel `/api` rewrite). */
export const assistantUrl = () => new URL(`${API_BASE.replace(/\/$/, "")}/app/mcp`, window.location.origin).href;

type BrandOut = components["schemas"]["BrandOut"];

/** The brand as @zm/ui draws it (S3-39): the API signs its links as paths on itself. */
export function brandLook(brand: BrandOut | null | undefined): BrandLook | undefined {
  if (!brand) return undefined;
  const at = (path: string | null) => (path ? API_BASE.replace(/\/$/, "") + path : null);
  return { seed: brand.seed, fillerSeed: brand.filler_seed, logoUrl: at(brand.logo_url), markUrl: at(brand.mark_url) };
}

const WORKSPACE_KEY = "zm:workspace";
const OFFLINE = "Can't reach Z-Matrix right now. Check your connection and try again.";

/** The workspace chosen on the landing page, kept for this tab so /login survives a reload. */
export function savedWorkspace(): Workspace | null {
  try {
    const raw = sessionStorage.getItem(WORKSPACE_KEY);
    return raw ? (JSON.parse(raw) as Workspace) : null;
  } catch {
    return null;
  }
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
  previewAsk = {};
  setSentryTag("client", undefined);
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
  try {
    sessionStorage.removeItem(WORKSPACE_KEY); // the first client's look, which the reload would start with
  } catch {
    // Blocked storage: nothing was kept.
  }
  watchers.forEach((changed) => changed());
}

export const signedIn = () => token !== null;

/** Preview (#42): the owner console's 15-minute read-only token is this tab's whole session. It
 * has no refresh cookie, so it ends with the token or a reload. */
export function startPreview(previewToken: string, asked: PreviewAsk = {}) {
  forget();
  token = previewToken;
  previewAsk = asked;
}

/** The preview studio (S3-42): what a preview shows, switched without a new token. `as` is
 * `<department>:<level>` or `initiator`; each is a header on every read (zm_api.context). */
export type PreviewAsk = { as?: string; seed?: number; release?: "draft" | "live"; look?: ZmLookOverride };

export const previewAsked = (): PreviewAsk => previewAsk;

/** Switches what the preview shows; the caller refetches. */
export function askPreview(change: PreviewAsk) {
  previewAsk = { ...previewAsk, ...change };
}

api.use({
  onRequest({ request, schemaPath }) {
    if (stopped && !schemaPath.startsWith("/auth/")) throw new Error("Someone else signed in"); // signing in here still works
    const { as, seed, release } = previewAsk;
    if (as) request.headers.set("X-Preview-As", as);
    if (seed) request.headers.set("X-Preview-Seed", String(seed));
    if (release === "live") request.headers.set("X-Preview-Release", "live");
    return request;
  },
});

/** `X-Preview-As` (zm_api.context.parse_persona): `initiator`, or department levels `<department>:<level>[@<region>]`
 * joined by `,`, then `+<role>` for each role held; a persona may hold only roles (`+cfo`). */
const SEAT = "[a-z][a-z0-9_]*:[1-9]\\d?(@[a-z][a-z0-9]*)?";
const PERSONA = new RegExp(`^(initiator|${SEAT}(,${SEAT})*(\\+[a-z][a-z0-9_]*)*|(\\+[a-z][a-z0-9_]*)+)$`);

/** What `/preview?as=&seed=&release=&theme=&accent=&scheme=` asks for (S3-42): the owner
 * console's compare grid opens each cell with its own. Anything malformed is left out. */
export function previewAskFrom(search: string): PreviewAsk {
  const q = new URLSearchParams(search);
  const as = q.get("as") ?? "";
  const seed = Number(q.get("seed"));
  const theme = q.get("theme");
  const accent = q.get("accent");
  const scheme = q.get("scheme");
  const look: ZmLookOverride = {
    ...(theme ? { theme } : {}),
    ...(accent ? { accent } : {}),
    ...(scheme === "light" || scheme === "dark" ? { scheme } : {}),
  };
  return {
    ...(PERSONA.test(as) ? { as } : {}),
    ...(Number.isInteger(seed) && seed > 0 ? { seed } : {}),
    ...(q.get("release") === "live" ? { release: "live" as const } : {}),
    ...(Object.keys(look).length ? { look } : {}),
  };
}

export async function findWorkspace(code: string): Promise<Outcome<Workspace>> {
  try {
    const { data, response } = await api.POST("/auth/workspace", { body: { workspace_code: code } });
    if (data) {
      const workspace = { ...data, code };
      try {
        sessionStorage.setItem(WORKSPACE_KEY, JSON.stringify(workspace));
      } catch {
        // Blocked storage: the workspace lasts until a reload.
      }
      return { ok: true, value: workspace };
    }
    const message =
      response.status === 429
        ? "Too many attempts. Wait a minute and try again."
        : response.status === 403 // revoked by the owner (an unpaid bill): the API says so
          ? "This workspace is paused. Ask your administrator."
          : "We couldn't find that workspace. Check the code and try again.";
    return { ok: false, message };
  } catch {
    return { ok: false, message: OFFLINE };
  }
}

/** What a refused sign-in says when it isn't about the password: too many attempts, or the server is full. */
const wait = (status: number): string | null =>
  status === 429 ? "Too many attempts. Wait a few minutes and try again." : status === 503 ? "Z-Matrix is busy. Try again in a moment." : null;

export async function signIn(code: string, email: string, password: string): Promise<Outcome<null>> {
  try {
    const { data, response } = await api.POST("/auth/login", { body: { workspace_code: code, email, password } });
    if (!data) return { ok: false, message: wait(response.status) ?? "Wrong email or password." };
    drop(); // a renewal still on its way was for whoever was here before
    keep(data);
    return { ok: true, value: null };
  } catch {
    return { ok: false, message: OFFLINE };
  }
}

/** Sets an invited person's password from the emailed `/invite/<token>` link and signs them in (S2-23). */
export async function acceptInvite(inviteToken: string, password: string): Promise<Outcome<null>> {
  try {
    const { data, error, response } = await api.POST("/auth/invite/accept", { body: { token: inviteToken, password } });
    if (!data) {
      const message =
        wait(response.status) ??
        (response.status === 404
          ? "This invite link is invalid or has expired. Ask your administrator for a new one."
          : error?.errors?.some((e) => e.path === "/password")
            ? "Choose a password of at least 12 characters."
            : "We couldn't set your password. Try again, or ask your administrator for help.");
      return { ok: false, message };
    }
    drop(); // a renewal still on its way was for whoever was here before
    keep(data);
    return { ok: true, value: null };
  } catch {
    return { ok: false, message: OFFLINE };
  }
}

/** A new access token from the refresh cookie; true when signed in. */
export function refresh(): Promise<boolean> {
  if (stopped) return Promise.resolve(false);
  const started = generation;
  inflight ??= (async () => {
    try {
      const { data } = await api.POST("/auth/refresh");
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
    await api.POST("/auth/logout");
  } catch {
    // Offline: the cookie stays until it expires; the token is already gone.
  }
}

export async function loadMe(): Promise<Me | null> {
  const { data } = await api.GET("/app/me");
  if (data) setSentryTag("client", data.client.slug); // errors from here on name the client (#60)
  return data ?? null;
}

/** The signed-in user, signing in silently from the refresh cookie after a reload; null = signed out. */
export async function currentUser(): Promise<Me | null> {
  return signedIn() || (await refresh()) ? loadMe() : null;
}

/** The active release's screens for this user (#27); null before the client's first publish. */
export async function loadUi(): Promise<AppUi | null> {
  const { data, response } = await api.GET("/app/ui");
  if (data) return completeUi(data);
  if (response.status === 404) return null;
  throw new Error(`GET /app/ui answered ${response.status}`);
}

type UiFlow = components["schemas"]["UiFlow"];
/** A flow as an API older than this app sends it, without what #438 added. */
type OlderFlow = Omit<UiFlow, "case_label_plural" | "icon"> & Partial<Pick<UiFlow, "case_label_plural" | "icon">>;

/**
 * The release with what an older API leaves out filled in as the API fills it (`zm_schema.locale`: the label + "s",
 * "folder"). The app and the API deploy separately, so for a few minutes a new app can talk to the old API; without
 * this every block that writes a flow's plural would throw. `locale` needs nothing: `setLocale` takes none.
 */
export function completeUi(ui: AppUi): AppUi {
  const flows: readonly OlderFlow[] = ui.flows;
  return {
    ...ui,
    flows: flows.map((f) => ({ ...f, case_label_plural: f.case_label_plural ?? `${f.case_label}s`, icon: f.icon ?? "folder" })),
  };
}
