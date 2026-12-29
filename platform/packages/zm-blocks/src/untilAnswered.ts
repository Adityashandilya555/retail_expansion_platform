// A write that is safe to repeat (it carries its Idempotency-Key) on a connection that loses requests or replies: the same
// request goes again until the server gives a clear answer. Without one nobody can say whether it landed.
export type Answer = { data?: unknown; error?: unknown; response: Response };

/** Why nothing is known yet: the browser says it is offline, the server can't take it now, or no reply came. */
export type Waiting = "offline" | "busy" | "weak";

export const ANSWER_MS = 30_000; // how long one try may take
export const GIVE_UP_MS = 60 * 60_000;
const LONGEST_MS = 60_000;

/** A gateway or a restart answered, or the server is overloaded: not what became of the request. */
const unclear = (status: number) => status === 502 || status === 503 || status === 504;

/** 1, 2, 4… up to 60 seconds, at a random moment in the second half of it, so that many browsers whose connection came back at once don't all
 * send at once. */
export const pause = (tries: number) => Math.min(LONGEST_MS, 1000 * 2 ** tries) * (0.5 + Math.random() / 2);

/** Resolves early once the browser says the connection is back. */
const waited = (ms: number) =>
  new Promise<void>((done) => {
    const end = () => {
      clearTimeout(timer);
      window.removeEventListener("online", end);
      done();
    };
    const timer = setTimeout(end, ms);
    window.addEventListener("online", end);
  });

/** What `send` was answered; null after an hour without a clear answer. `onWaiting` is told why each time one didn't come. */
export async function untilAnswered<A extends Answer>(send: (signal: AbortSignal) => Promise<A>, onWaiting: (why: Waiting) => void): Promise<A | null> {
  const until = Date.now() + GIVE_UP_MS;
  for (let tries = 0; ; tries++) {
    let after = 0;
    let why: Waiting = "weak";
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), ANSWER_MS);
    // said while the first try is still out: a button that only spins says nothing
    const slow = setTimeout(() => onWaiting("weak"), ANSWER_MS / 2);
    try {
      const answer = await send(abort.signal);
      if (!unclear(answer.response.status)) return answer;
      why = "busy";
      after = (Number(answer.response.headers.get("Retry-After")) || 0) * 1000;
    } catch {
      if (!navigator.onLine) why = "offline";
    } finally {
      clearTimeout(timer);
      clearTimeout(slow);
    }
    onWaiting(why);
    const ms = Math.max(after, pause(tries));
    if (Date.now() + ms > until) return null;
    await waited(ms);
  }
}
