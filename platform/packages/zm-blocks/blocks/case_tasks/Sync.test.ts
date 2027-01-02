import type { components } from "@zm/api-client";
import type { FieldSchema } from "@zm/forms";
import { expect, test } from "vitest";
import { sampleTask } from "../../src/test";
import { changedOn, merged } from "./Sync";

type TaskDetail = components["schemas"]["TaskDetail"];
const props = { rent: { title: "Rent", "x-zm-type": "number" }, owner: { title: "Owner", "x-zm-type": "user" }, note: { title: "Note" } } as Record<string, FieldSchema>;
const at = (n: number) => `2026-12-29T09:0${n}:00Z`;
const row = (id: number, value?: unknown) => ({ id, at: at(id), by_name: "Dev", value });
const page = (more: Partial<TaskDetail> = {}): TaskDetail => ({ ...sampleTask, show: { deposit: 5 }, show_labels: { deposit: "Deposit" }, watched: { rent: row(1, 100), deposit: row(1) }, ...more });
const draft = (version: number, fields: string[]) => ({ version, visible: true, saved_at: at(5), saved_by_name: "Bina", files: [], fields: Object.fromEntries(fields.map((f) => [f, { by: "b", by_name: "Bina", at: at(5) }])) });
const sync = (now: TaskDetail, typed: Record<string, unknown>, base: Record<string, unknown> = typed, version = 0) => merged({ page: page(), now, props, typed, base, version });

test("a value shown changed: named with what it was; the same value saved again is no change", () => {
  expect(changedOn(page(), page({ show: { deposit: 9 }, watched: { rent: row(1, 100), deposit: row(2) } }), props)).toMatchObject([{ field: "deposit", label: "Deposit", was: 5, now: 9, by: "Dev" }]);
  expect(changedOn(page(), page({ watched: { rent: row(2, 100), deposit: row(2) } }), props)).toEqual([]);
});

test("an older read that arrives late changes nothing", () => {
  expect(changedOn(page({ watched: { rent: row(3, 300) } }), page(), { rent: props.rent as FieldSchema })).toEqual([]);
});

test("a field of the form: theirs when I left it, mine when only I changed it, asked when both did", () => {
  const now = page({ watched: { rent: row(2, 200), deposit: row(1) } });
  expect(sync(now, { rent: 100, note: "typed" })).toMatchObject({ take: { rent: 200 }, choices: [], seen: { rent: 2 } });
  expect(sync(page(), { rent: 150 })).toMatchObject({ take: {}, choices: [] });
  expect(sync(now, { rent: 150 }, { rent: 100 })).toMatchObject({ take: {}, choices: [{ field: "rent", mine: 150, theirs: 200, saved: false, seen: 2 }], seen: {} });
  expect(sync(now, { rent: 200 }, { rent: 100 })).toMatchObject({ take: {}, choices: [], seen: { rent: 2 } }); // we agree
});

test("an answer I typed and saved before is mine too: a changed case value doesn't take its place", () => {
  const now = page({ watched: { rent: row(2, 200), deposit: row(1) } });
  expect(sync(now, { rent: 150 }, { rent: 150 }, 1)).toMatchObject({ take: {}, choices: [{ field: "rent", mine: 150, theirs: 200 }] });
});

test("answers saved elsewhere: what I left is taken, a person by id; what I typed alone stays", () => {
  const now = page({ prefill: { rent: 100, owner: "u-2", note: "theirs" }, draft: draft(3, ["owner", "note", "rent"]) });
  const found = sync(now, { rent: 175, owner: "u-1", note: "mine" }, { rent: 100, owner: "u-1", note: "" });
  expect(found.take).toEqual({ owner: "u-2" });
  expect(found.choices).toMatchObject([{ field: "note", mine: "mine", theirs: "theirs", saved: true }]); // rent is only mine
  expect(found.saved).toEqual({ owner: "u-2", note: "mine" }); // so mine isn't saved over theirs before I choose
});

test("a locked field follows what it takes its value from, which the page names", () => {
  const from = { terms: { title: "Agreed terms", "x-zm-default-from": { field: "loi_terms", edit: "locked" } } } as unknown as Record<string, FieldSchema>;
  const shows = (value: string, id: number) => page({ show: {}, prefill: { terms: value }, show_labels: { loi_terms: "LOI terms" }, watched: { loi_terms: row(id, value) } });
  const [then, now] = [shows("Old", 1), shows("New", 2)];
  expect(changedOn(then, now, from)).toMatchObject([{ field: "loi_terms", label: "LOI terms", was: "Old", now: "New" }]);
  const found = merged({ page: then, now, props: from, typed: { terms: "Old" }, base: { terms: "Old" }, version: 0 });
  expect(found).toMatchObject({ take: { terms: "New" }, choices: [] });
  const empty = { ...now, prefill: {} };
  expect(merged({ page: then, now: empty, props: from, typed: { terms: "By hand" }, base: {}, version: 0 }).take).toEqual({});
  const locked = { ...then, form: { ...then.form, schema: { type: "object", properties: { terms: { ...from.terms, readOnly: true } } } } } as TaskDetail;
  expect(merged({ page: locked, now: empty, props: from, typed: { terms: "Old" }, base: { terms: "Old" }, version: 0 }).take).toEqual({ terms: "" }); // nobody gave that one
});

test("a missing approval asked for other entries: told before, and not as a value after", () => {
  const [then, now] = [page({ watched: { "*": row(1) } }), page({ watched: { "*": row(2) } })];
  expect(changedOn(then, now, props)).toMatchObject([{ label: "What you are asked to approve" }]);
  expect(merged({ page: then, now, props, typed: {}, base: {}, version: 0 }).news).toEqual([]);
});
