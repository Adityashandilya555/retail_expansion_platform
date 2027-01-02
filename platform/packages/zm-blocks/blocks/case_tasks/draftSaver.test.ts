import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { AUTOSAVE_MS, CHANGED, CONFLICT, DraftSaver, SAVING, type SaveResult, type SaveState } from "./draftSaver";

beforeEach(() => void vi.useFakeTimers());
afterEach(() => void vi.useRealTimers());

function saver(answers: SaveResult[] = [], version = 0) {
  const sent: { changes: Record<string, unknown>; version: number }[] = [];
  const states: SaveState[] = [];
  let next = version;
  const s = new DraftSaver(
    version,
    async (changes, at) => {
      sent.push({ changes, version: at });
      await new Promise((r) => setTimeout(r, 100));
      return answers.shift() ?? { version: ++next };
    },
    (state) => states.at(-1) !== state && states.push(state),
  );
  return { s, sent, states };
}

test("only what changed is saved, two seconds after the last change, and each save names the last version", async () => {
  const { s, sent, states } = saver();
  s.allow(true);
  s.change({ a: "x", b: "" }, { a: "", b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS - 1);
  s.change({ a: "xy", b: "" }, { a: "x", b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS - 1);
  expect(sent).toEqual([]);
  await vi.advanceTimersByTimeAsync(200);
  s.change({ a: "", b: 2 }, { a: "xy", b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 200);
  expect(sent).toEqual([
    { changes: { a: "xy" }, version: 0 },
    { changes: { a: null, b: 2 }, version: 1 },
  ]);
  expect(states).toEqual(["", CHANGED, SAVING, "", CHANGED, SAVING, ""]);
});

test("two saves asked for at once send one, and what is typed meanwhile goes with the next", async () => {
  const { s, sent } = saver();
  s.allow(true);
  s.change({ a: 1 }, {});
  const both = Promise.all([s.flush(), s.flush(), s.flush()]);
  s.change({ a: 1, b: 2 }, { a: 1 });
  await vi.advanceTimersByTimeAsync(500);
  expect(await both).toEqual([true, true, true]);
  expect(sent).toEqual([
    { changes: { a: 1 }, version: 0 },
    { changes: { b: 2 }, version: 1 },
  ]);
});

test("typing in a field whose saved value is still to be chosen doesn't save over it; the others go on", async () => {
  const { s, sent } = saver([], 4);
  s.allow(true);
  s.change({ a: 150, b: "" }, { a: 100, b: "" });
  s.rebase(4, { a: 150 }, { a: 150, b: "" }, {}); // as Sync does: 200 is saved
  s.choose([{ field: "a", saved: true }]);
  s.change({ a: 160, b: "x" }, { a: 150, b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(sent).toEqual([{ changes: { b: "x" }, version: 4 }]);
  expect(await s.flush()).toBe(false); // so the step isn't handed on without it
  expect(s.unsaved).toBe(true);
  s.rebase(s.version, { a: 200 }, { a: 160, b: "x" }, {}); // Keep mine
  s.choose([]);
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(sent.slice(1)).toEqual([{ changes: { a: 160 }, version: 5 }]);
  expect(s.unsaved).toBe(false);
});

test("Sync waits for a save on its way, whose late reply can't undo it, and holds the next one back", async () => {
  const { s, sent } = saver();
  s.allow(true);
  s.change({ a: 1, b: "" }, { a: "", b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 50); // sent, not answered
  const order: string[] = [];
  const synced = s.apart(async () => {
    order.push(`from version ${s.version}`);
    await new Promise((r) => setTimeout(r, AUTOSAVE_MS * 3));
    s.rebase(7, { a: 5 }, { a: 5, b: "x" }, {});
  });
  s.change({ a: 1, b: "x" }, { a: 1, b: "" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 3);
  expect([order, sent.length]).toEqual([["from version 1"], 1]);
  s.change({ a: 5, b: "x" }, { a: 1, b: "x" });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 3);
  await synced;
  expect(sent.slice(1)).toEqual([{ changes: { b: "x" }, version: 7 }]);
});

test("a Sync that fails leaves what was typed to be saved", async () => {
  const { s, sent } = saver();
  s.allow(true);
  s.change({ a: 1 }, {});
  await expect(s.apart(() => Promise.reject(new Error("no")))).rejects.toThrow("no");
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 200);
  expect(sent).toEqual([{ changes: { a: 1 }, version: 0 }]);
});

test("a choice against a value that isn't in the saved answers is saved as typed", async () => {
  const { s, sent } = saver();
  s.allow(true);
  s.change({ a: 150 }, { a: 100 });
  s.choose([{ field: "a", saved: false }]);
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(sent).toEqual([{ changes: { a: 150 }, version: 0 }]);
});

test("what was typed before taking the step is saved once it is taken", async () => {
  const { s, sent } = saver();
  s.change({ a: 1 }, {});
  expect(await s.flush()).toBe(true);
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(sent).toEqual([]);
  s.allow(true);
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 200);
  expect(sent).toEqual([{ changes: { a: 1 }, version: 0 }]);
});

test("a conflict stops saving for good; another failure is tried again", async () => {
  const { s, sent, states } = saver([{ message: "down" }, { conflict: true }], 3);
  s.allow(true);
  s.change({ a: 1 }, {});
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 200);
  expect(states.at(-1)).toBe("Not saved: down");
  const again = s.flush();
  await vi.advanceTimersByTimeAsync(200);
  expect(await again).toBe(false);
  s.change({ a: 2 }, { a: 1 });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(await s.flush()).toBe(false);
  expect(sent.map((x) => x.version)).toEqual([3, 3]);
  expect(states.at(-1)).toBe(CONFLICT);
  expect(s.conflicted).toBe(true); // so the form isn't submitted over the answers saved elsewhere
});

test("a submit waits for the save on its way and starts no other until it failed", async () => {
  const { s, sent } = saver();
  s.allow(true);
  s.change({ a: 1 }, {});
  void s.flush();
  let paused = false;
  void s.pause(true).then(() => (paused = true));
  await vi.advanceTimersByTimeAsync(50);
  expect(paused).toBe(false);
  await vi.advanceTimersByTimeAsync(100);
  expect(paused).toBe(true);
  s.change({ a: 2 }, { a: 1 });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS * 2);
  expect(sent).toHaveLength(1);
  void s.pause(false);
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 200);
  expect(sent).toHaveLength(2);
});

test("a save whose reply is lost goes again as it was, then what was typed since: nobody else's change is seen in it", async () => {
  // the API as step_drafts.save behaves: the very same save over the version before is known, any other older version is a conflict
  let row: { version: number; last: string } = { version: 0, last: "" };
  let lose = true;
  const sent: unknown[] = [];
  const s = new DraftSaver(
    0,
    async (changes, version) => {
      sent.push({ changes, version });
      if (version !== row.version && !(row.version === version + 1 && row.last === JSON.stringify(changes))) return { conflict: true };
      if (version === row.version) row = { version: version + 1, last: JSON.stringify(changes) };
      if (lose) {
        lose = false;
        throw new TypeError("Failed to fetch");
      }
      return { version: row.version };
    },
    () => {},
  );
  s.allow(true);
  s.change({ rent: 90000 }, {});
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS);
  s.change({ rent: 90000, note: "6 months deposit" }, { rent: 90000 });
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 5000);
  expect(sent).toEqual([
    { changes: { rent: 90000 }, version: 0 },
    { changes: { rent: 90000 }, version: 0 },
    { changes: { note: "6 months deposit" }, version: 1 },
  ]);
  expect(s.conflicted).toBe(false);
  expect(s.version).toBe(2);
});

test("without a connection a save is tried again by itself, and a submit first settles it", async () => {
  let down = true;
  const s = new DraftSaver(
    4,
    async () => {
      if (down) throw new TypeError("Failed to fetch");
      return { version: 5 };
    },
    () => {},
  );
  s.allow(true);
  s.change({ a: 1 }, {});
  await vi.advanceTimersByTimeAsync(AUTOSAVE_MS + 10_000);
  await s.pause(true);
  await expect(s.settle()).rejects.toThrow();
  down = false;
  await s.settle();
  expect(s.version).toBe(5);
});
