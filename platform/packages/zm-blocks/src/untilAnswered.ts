// A write that is safe to repeat (it carries its Idempotency-Key) on a connection that loses requests or replies: the same
// request goes again until the server gives a clear answer. Without one nobody can say whether it landed.
export type Answer = { data?: unknown; error?: unknown; response: Response };

/** Why nothing is known yet: the browser says it is offline, the server can't take it now, or no reply came. */
export type Waiting = "offline" | "busy" | "weak";

export const ANSWER_MS = 30_000; // how long one try may take
export const GIVE_UP_MS = 60 * 60_000;
const LONGEST_MS = 60_000;
/** An error inside the server (500) may come after the request was done, so it goes again this often; one that stays is said. */
const ERROR_REPEATS = 3;

/** A gateway or a restart answered, the server is overloaded, or someone else was changing the case all the while it waited:
 * not what became of the request. */
export const unclear = ({ error, response }: Answer) =>
  [408, 429, 502, 503, 504].includes(response.status) || (!!error && typeof error === "object" && "code" in error && error.code === "case_busy");

/** 1, 2, 4… up to 60 seconds, at a random moment in the second half of it, so that many browsers whose connection came back at once don't all
 * send at once. */
export const pause = (tries: number) => Math.min(LONGEST_MS, 1000 * 2 ** tries) * (0.5 + Math.random() / 2);

/** Resolves early once the browser says the connection is back, or `ended`. */
const waited = (ms: number, ended?: AbortSignal) =>
  new Promise<void>((done) => {
    const end = () => {
      clearTimeout(timer);
      window.removeEventListener("online", end);
      ended?.removeEventListener("abort", end);
      done();
    };
    const timer = setTimeout(end, ms);
    window.addEventListener("online", end);
    ended?.addEventListener("abort", end);
  });

/** What `send` was answered; null after an hour without a clear answer, and once `ended`. `onWaiting` is told why each time
 * one didn't come. */
export async function untilAnswered<A extends Answer>(send: (signal: AbortSignal) => Promise<A>, onWaiting: (why: Waiting) => void, ended?: AbortSignal): Promise<A | null> {
  const until = Date.now() + GIVE_UP_MS;
  let errors = 0;
  for (let tries = 0; !ended?.aborted; tries++) {
    let after = 0;
    let why: Waiting = "weak";
    const abort = new AbortController();
    const stop = () => abort.abort();
    const timer = setTimeout(stop, ANSWER_MS);
    ended?.addEventListener("abort", stop);
    // said while the first try is still out: a button that only spins says nothing
    const slow = setTimeout(() => onWaiting("weak"), ANSWER_MS / 2);
    try {
      const answer = await send(abort.signal);
      if (!unclear(answer) && !(answer.response.status >= 500 && errors++ < ERROR_REPEATS)) return answer;
      why = "busy";
      after = Math.min(LONGEST_MS, (Number(answer.response.headers.get("Retry-After")) || 0) * 1000);
    } catch {
      if (!navigator.onLine) why = "offline";
    } finally {
      clearTimeout(timer);
      clearTimeout(slow);
      ended?.removeEventListener("abort", stop);
    }
    onWaiting(why);
    const ms = Math.max(after, pause(tries));
    if (Date.now() + ms > until) return null;
    await waited(ms, ended);
  }
  return null;
}
