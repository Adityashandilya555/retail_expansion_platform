import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ANSWER_MS, GIVE_UP_MS, pause, untilAnswered, type Waiting } from "./untilAnswered";

beforeEach(() => void vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const answer = (status: number, headers: Record<string, string> = {}) => ({ response: new Response(null, { status, headers }) });

test("a clear answer ends it, a refusal too; a gateway's or no answer goes again", async () => {
  const why: Waiting[] = [];
  const answers = [() => answer(502), () => Promise.reject(new TypeError("Failed to fetch")), () => answer(422)];
  const send = vi.fn(async () => await (answers.shift() as () => Promise<ReturnType<typeof answer>>)());
  const done = untilAnswered(send, (w) => why.push(w));
  await vi.advanceTimersByTimeAsync(5000);
  expect((await done)?.response.status).toBe(422);
  expect(send).toHaveBeenCalledTimes(3);
  expect(why).toEqual(["busy", "weak"]);
});

test("Retry-After is waited for", async () => {
  const send = vi.fn().mockResolvedValueOnce(answer(503, { "Retry-After": "20" })).mockResolvedValue(answer(200));
  void untilAnswered(send, () => {});
  await vi.advanceTimersByTimeAsync(19_000);
  expect(send).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(2000);
  expect(send).toHaveBeenCalledTimes(2);
});

test("a server that says to come back tomorrow is asked again within the minute", async () => {
  const send = vi.fn().mockResolvedValueOnce(answer(503, { "Retry-After": "86400" })).mockResolvedValue(answer(200));
  void untilAnswered(send, () => {});
  await vi.advanceTimersByTimeAsync(60_000);
  expect(send).toHaveBeenCalledTimes(2);
});

test("someone else changing the case, and too many requests, say nothing about this one: it goes again", async () => {
  const busy = { ...answer(409), error: { code: "case_busy" } };
  const send = vi.fn().mockResolvedValueOnce(busy).mockResolvedValueOnce(answer(429)).mockResolvedValueOnce(answer(408)).mockResolvedValue({ ...answer(409), error: { code: null } });
  const done = untilAnswered(send, () => {});
  await vi.advanceTimersByTimeAsync(10_000);
  expect((await done)?.response.status).toBe(409);
  expect(send).toHaveBeenCalledTimes(4);
});

test("an error inside the server may come after it was done: asked again, but not for an hour", async () => {
  const once = vi.fn().mockResolvedValueOnce(answer(500)).mockResolvedValue(answer(200));
  const landed = untilAnswered(once, () => {});
  const always = vi.fn().mockResolvedValue(answer(500));
  const broken = untilAnswered(always, () => {});
  await vi.advanceTimersByTimeAsync(10_000);
  expect((await landed)?.response.status).toBe(200);
  expect((await broken)?.response.status).toBe(500);
  expect([once, always].map((f) => f.mock.calls.length)).toEqual([2, 4]);
});

test("a request nobody answers is given up on, and goes again", async () => {
  const send = vi.fn((signal: AbortSignal) => new Promise<never>((_, no) => signal.addEventListener("abort", () => no(new Error("aborted")))));
  const why: Waiting[] = [];
  void untilAnswered(send, (w) => why.push(w));
  await vi.advanceTimersByTimeAsync(ANSWER_MS / 2);
  expect([why, send.mock.calls.length]).toEqual([["weak"], 1]); // said while still waiting
  await vi.advanceTimersByTimeAsync(ANSWER_MS / 2 + 1100);
  expect(send).toHaveBeenCalledTimes(2);
});

test("offline it says so, and goes as soon as the connection is back", async () => {
  const online = vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
  const why: Waiting[] = [];
  let down = true;
  const send = vi.fn(async () => {
    if (down) throw new TypeError("Failed to fetch");
    return answer(200);
  });
  const done = untilAnswered(send, (w) => why.push(w));
  await vi.advanceTimersByTimeAsync(300_000);
  expect(new Set(why)).toEqual(new Set(["offline"]));
  down = false;
  online.mockReturnValue(true);
  window.dispatchEvent(new Event("online"));
  await vi.advanceTimersByTimeAsync(1);
  expect((await done)?.response.status).toBe(200);
});

test("it stops after an hour, having asked at most about once a minute", async () => {
  const send = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
  const done = untilAnswered(send, () => {});
  await vi.advanceTimersByTimeAsync(GIVE_UP_MS);
  expect(await done).toBeNull();
  expect(send.mock.calls.length).toBeLessThan(130);
});

test("a hundred browsers whose connection fails at once don't come back at once", () => {
  const at = Array.from({ length: 100 }, () => pause(3));
  expect(Math.min(...at)).toBeGreaterThanOrEqual(4000);
  expect(Math.max(...at)).toBeLessThanOrEqual(8000);
  expect(Math.max(...at) - Math.min(...at)).toBeGreaterThan(2000);
});
