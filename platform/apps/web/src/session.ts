// Client sign-in (#22): the access token lives only in memory; the refresh token is an httpOnly
// cookie the API sets on /auth. One refresh at a time: two with the same cookie would look like a
// reused token, and the API would revoke the whole session.
import { createApiClient, type Problem, type components } from "@zm/api-client";
import type { BrandLook, ZmLookOverride } from "@zm/ui";
import { notifyError } from "@zm/ui";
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
// Bumped by forget(): a refresh started before a sign-out must not bring the session back.
let generation = 0;
const BUSY_RETRY_MS = 15_000;
let busy = false; // the last renewal got a 503: it says nothing about the session (#749)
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
  leavePreview(); // a person signed in to this tab
  token = t.access_token;
  clearTimeout(timer);
  timer = setTimeout(() => void refresh(), Math.max(t.expires_in - 60, 5) * 1000);
}

/** Drops the in-memory session (signing out, and between tests). */
export function forget() {
  generation += 1;
  clearTimeout(timer);
  token = null;
  inflight = null;
  leavePreview();
  setSentryTag("client", undefined);
}

export const signedIn = () => token !== null;

const PREVIEW_KEY = "zm:preview";
/** This tab as a preview: `on`; `ended` once its token is refused or a reload lost it; null for a person's own session.
 * `problem`: why the draft can't be drawn now, while the last page that could be stays (issue 740). */
export type PreviewState = { status: "on" | "ended"; problem: string | null } | null;
let preview: PreviewState = null;
const watchers = new Set<() => void>();
const lastGood = new Map<string, string>(); // what each read answered while the draft could be drawn

function setPreview(next: PreviewState) {
  if (next?.status === preview?.status && next?.problem === preview?.problem) return;
  preview = next;
  for (const tell of watchers) tell();
}
export const previewState = (): PreviewState => preview;
export function watchPreview(tell: () => void): () => void {
  watchers.add(tell);
  return () => void watchers.delete(tell);
}

function leavePreview() {
  previewAsk = {};
  lastGood.clear();
  preview = null; // nobody is told: whoever leaves goes to another page, and this one mustn't ask who is signed in
  try {
    sessionStorage.removeItem(PREVIEW_KEY);
  } catch {
    // blocked storage: nothing was kept
  }
}

/** What this tab was asked to preview, kept so that a reload is still a preview; never its token. */
function savePreviewAsk() {
  try {
    sessionStorage.setItem(PREVIEW_KEY, JSON.stringify(previewAsk));
  } catch {
    // blocked storage: a reload goes to the sign-in page
  }
}

/** Preview (#42): the owner console's 15-minute read-only token is this tab's whole session. It has no refresh cookie, so
 * it ends with the token or a reload, unless the console that frames it hands it another (`renewPreview`). */
export function startPreview(previewToken: string, asked: PreviewAsk = {}) {
  forget();
  token = previewToken;
  previewAsk = asked;
  savePreviewAsk();
  setPreview({ status: "on", problem: null });
}

/** The next token of the same preview, from the console's live preview (issue 740). */
export function renewPreview(previewToken: string) {
  if (!preview) return;
  token = previewToken;
  setPreview({ status: "on", problem: preview.problem });
}

/** The origin of an address; null for one that isn't an address. Every user's app reads this as it loads, so a mistyped
 * setting must not stop it. */
export function originOf(address: string): string | null {
  try {
    const url = new URL(address.trim());
    return /^https?:$/.test(url.protocol) ? url.origin : null;
  } catch {
    return null;
  }
}

/** The console's own address: the only one a preview takes a token from, or asks for one. Null: none, so a preview ends with
 * its first token. */
export const CONSOLE = originOf(import.meta.env.VITE_CONSOLE_URL ?? "http://localhost:5174");

/** Tells the console around this preview something; nobody, outside its frame. */
export function tellConsole(message: { type: string } & Record<string, unknown>) {
  if (CONSOLE && window.parent !== window) window.parent.postMessage(message, CONSOLE);
}

/** The preview studio (S3-42): what a preview shows, switched without a new token. `as` is
 * `<department>:<level>` or `initiator`; each is a header on every read (zm_api.context). */
export type PreviewAsk = { as?: string; /** A step that one more sample case has open. */ step?: string; seed?: number; release?: "draft" | "live"; look?: ZmLookOverride };

export const previewAsked = (): PreviewAsk => previewAsk;

/** Switches what the preview shows; the caller refetches. */
export function askPreview(change: PreviewAsk) {
  previewAsk = { ...previewAsk, ...change };
  savePreviewAsk();
}

const readKey = (r: Request) => [r.url, ...["X-Preview-As", "X-Preview-Seed", "X-Preview-Release", "X-Preview-Step"].map((h) => r.headers.get(h) ?? "")].join(" ");

api.use({
  // a preview only (issue 740): while a half-made edit leaves a draft that can't be drawn, every read answers 422; the
  // page then keeps what it last had, and says why. Only a 401 ends a preview.
  async onResponse({ request, response }) {
    if (preview?.status !== "on" || request.method !== "GET") return undefined;
    if (response.status === 401) {
      token = null;
      setPreview({ status: "ended", problem: null });
      return undefined;
    }
    const key = readKey(request);
    if (response.ok) {
      lastGood.set(key, await response.clone().text());
      if (new URL(request.url).pathname.endsWith("/app/ui")) setPreview({ status: "on", problem: null });
      return undefined;
    }
    if (response.status !== 422) return undefined;
    const said = (await response.clone().json().catch(() => null)) as { detail?: string | null } | null;
    setPreview({ status: "on", problem: said?.detail ?? "The draft can't be drawn." });
    const kept = lastGood.get(key);
    return kept === undefined ? undefined : new Response(kept, { status: 200, headers: { "content-type": "application/json" } });
  },
  onRequest({ request }) {
    const { as, seed, release, step } = previewAsk;
    if (as) request.headers.set("X-Preview-As", as);
    if (seed) request.headers.set("X-Preview-Seed", String(seed));
    if (release === "live") request.headers.set("X-Preview-Release", "live");
    if (step) request.headers.set("X-Preview-Step", step);
    return request;
  },
});

// A read the API had no database connection for (#749): blocks only say what didn't load, so its
// words go here, once however many reads of the page were refused. A change shows its own error.
api.use({
  async onResponse({ request, response }) {
    if (request.method !== "GET" || response.status !== 503) return;
    const problem = (await response.clone().json().catch(() => null)) as Problem | null;
    if (problem?.code === "busy" && problem.detail) notifyError(problem.detail, "busy");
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
    keep(data);
    return { ok: true, value: null };
  } catch {
    return { ok: false, message: OFFLINE };
  }
}

/** A new access token from the refresh cookie; true when signed in. */
export function refresh(): Promise<boolean> {
  const started = generation;
  inflight ??= (async () => {
    busy = false;
    try {
      const { data, response } = await api.POST("/auth/refresh");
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
    await api.POST("/auth/logout");
  } catch {
    // Offline: the cookie stays until it expires; the token is already gone.
  }
}

export async function loadMe(): Promise<Me | null> {
  const { data, error, response } = await api.GET("/app/me");
  // a draft that can't be drawn yet isn't a signed-out preview (issue 740)
  if (!data && preview && response.status !== 401) throw new Error(error?.detail ?? `GET /app/me answered ${response.status}`);
  if (response.status >= 500 || response.status === 429) throw new Error(`GET /app/me answered ${response.status}`); // says nothing about the session
  if (data) setSentryTag("client", data.client.slug); // errors from here on name the client (#60)
  return data ?? null;
}

/** Whether this tab was a preview before a reload: it has ended then, until the console hands it a token. */
function reloadedPreview(): boolean {
  if (preview) return true;
  try {
    const kept = sessionStorage.getItem(PREVIEW_KEY);
    if (kept === null) return false;
    previewAsk = JSON.parse(kept) as PreviewAsk;
  } catch {
    return false;
  }
  setPreview({ status: "ended", problem: null });
  return true;
}

/** The signed-in user, signing in silently from the refresh cookie after a reload; null = signed out. */
export async function currentUser(): Promise<Me | null> {
  if (!signedIn() && reloadedPreview()) return null; // never this browser's own session in a preview's place
  if (signedIn() || (await refresh())) return loadMe();
  if (busy) throw new Error("POST /auth/refresh answered 503"); // Retry, not the sign-in page
  return null;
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
