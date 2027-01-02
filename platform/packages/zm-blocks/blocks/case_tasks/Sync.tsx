// What was saved under an open form, and Sync: the page says so and changes nothing until the person asks. Someone deciding goes by
// what they see, and someone typing loses nothing.
import { Button, Group, Stack, Text } from "@mantine/core";
import type { components } from "@zm/api-client";
import type { FieldSchema, FormSchema } from "@zm/forms";
import { Notice, numberFormat, timeText } from "@zm/ui";
import { FieldValue, UNSEEN } from "../../src/cases";
import { same } from "./draftSaver";

type TaskDetail = components["schemas"]["TaskDetail"];
type Props = Record<string, FieldSchema>;
type Drawn = { field: string; label: string; property: FieldSchema };

/** A value the page shows, as it was and as it is now. */
export type News = Drawn & { was: unknown; now: unknown; by: string | null; at: string };
/** A field of the form that the person and someone else both changed. `saved`: theirs is in the step's saved answers. */
export type Choice = Drawn & { mine: unknown; theirs: unknown; by: string | null; at: string; saved: boolean; seen?: number };

const own = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);

/** A field as the page draws it: the form's, else one it shows with its type and unit. */
const drawn = (d: TaskDetail, props: Props, field: string): Drawn => ({
  field,
  label: props[field]?.title ?? d.show_labels[field] ?? field,
  property: props[field] ?? ({ "x-zm-type": d.show_types[field] ?? undefined, "x-zm-unit": d.show_units[field] ?? undefined } as FieldSchema),
});

/** What the page of `d` says of `field`: a form's own field by the case's newest value. */
const valueOn = (d: TaskDetail, props: Props, field: string) => (own(props, field) ? d.watched?.[field]?.value : (d.show[field] ?? d.given[field] ?? d.watched?.[field]?.value));

/** In `watched`, what a missing approval is asked for (issue 844): one number for all its entries, which stand above the form. */
const ENTRIES = "*";

/** The values of `page` that `now`, read later, has another of. */
export function changedOn(page: TaskDetail, now: TaskDetail, props: Props): News[] {
  return Object.entries(now.watched ?? {}).flatMap(([field, w]) => {
    const old = page.watched?.[field];
    // `now` may be the older of the two: a read that was on its way as the page synced
    if (!w || old?.id === w.id || (old && Date.parse(w.at) < Date.parse(old.at))) return [];
    if (field === ENTRIES) return [{ field, label: "What you are asked to approve", property: {} as FieldSchema, was: old?.id, now: w.id, by: null, at: w.at }];
    const [was, is] = [valueOn(page, props, field), valueOn(now, props, field)];
    return same(was, is) ? [] : [{ ...drawn(now, props, field), was, now: is, by: w.by_name, at: w.at }];
  });
}

/** A value from a read, as the form holds it: a person by id. */
export const asked = (property: FieldSchema | undefined, value: unknown): unknown => {
  const id = (v: unknown) => (v && typeof v === "object" && "id" in v ? v.id : v);
  if (property?.["x-zm-type"] !== "user") return value;
  return Array.isArray(value) ? value.map(id) : id(value);
};

type Merge = { page: TaskDetail; now: TaskDetail; props: Props; typed: Record<string, unknown>; base: Record<string, unknown>; version: number; open?: Choice[] };

/** What `now` brings to an open form. Of its own fields: `take` are those only someone else changed, `choices` those both did,
 * with those still `open` from before: what the person typed there stays theirs until they choose.
 * `saved`: what the step's saved answers hold of them now, and `seen` the case's rows they are over. */
export function merged({ page, now, props, typed, base, version, open = [] }: Merge) {
  const changed = changedOn(page, now, props);
  const take: Record<string, unknown> = {};
  const saved: Record<string, unknown> = {};
  const seen: Record<string, number> = {};
  let choices = open;
  const undecided = (field: string) => open.find((c) => c.field === field);
  const news = changed.filter((c) => !own(props, c.field) && c.field !== ENTRIES);

  // `before`: what the person's answer started from, to tell whether they changed it
  const one = (field: string, theirs: unknown, before: unknown, inDraft: boolean, by: string | null, at: string, id?: number) => {
    const held = asked(props[field], theirs);
    choices = choices.filter((c) => c.field !== field);
    if (inDraft) saved[field] = held;
    if (same(typed[field], held)) {
      if (id !== undefined) seen[field] = id;
    } else if (!undecided(field) && same(typed[field], before)) {
      take[field] = held ?? "";
      if (id !== undefined) seen[field] = id;
      news.push({ ...drawn(now, props, field), was: typed[field], now: theirs, by, at });
    } else {
      if (inDraft) saved[field] = typed[field]; // not saved over theirs before they choose
      choices = [...choices, { ...drawn(now, props, field), mine: typed[field], theirs, by, at, saved: inDraft, seen: id }];
    }
  };

  const draft = now.draft;
  const answers = (draft?.visible && draft.fields) || {};
  // not one that is as this form last saw it saved: there only the person has changed it, or nobody. While a saved one is
  // still to choose, `base` has the person's own instead
  const elsewhere = Object.keys(answers).filter((k) => own(props, k) && (undecided(k)?.saved || (draft?.version !== version && !same(asked(props[k], now.prefill[k]), base[k]))));
  for (const [field, f] of Object.entries(answers)) if (elsewhere.includes(field)) one(field, now.prefill[field], base[field], true, f.by_name, f.at, now.seen[field]);
  const was = (page.form.schema as FormSchema).properties;
  // nobody types a locked one: it follows the field it takes its value from, also when that is empty now
  for (const [field, p] of Object.entries(props)) {
    const from = p["x-zm-default-from"] as { edit?: string } | undefined;
    const held = asked(p, now.prefill[field]);
    if (from?.edit === "locked" && (!same(held, undefined) || was[field]?.readOnly === true) && !same(typed[field], held)) take[field] = held ?? "";
  }
  for (const c of changed) if (own(props, c.field) && !elsewhere.includes(c.field)) one(c.field, c.now, asked(c.property, c.was), false, c.by, c.at, now.watched?.[c.field]?.id);
  return { take, saved, seen, choices, news };
}

const by = (x: { by: string | null; at: string }) => `${x.by ? `${x.by}, ` : ""}${timeText(x.at)}`;
const Value = ({ of, value }: { of: Drawn; value: unknown }) =>
  value === undefined || value === null || value === "" ? (
    "empty"
  ) : typeof value === "number" && ["number", undefined].includes(of.property["x-zm-type"]) && !of.property["x-zm-unit"] ? (
    numberFormat().format(value) // as the form's panel draws it
  ) : (
    <FieldValue flow={undefined} field={of.field} property={of.property} value={value} />
  );

type SyncBarProps = { changed: News[]; conflict: boolean; news: News[]; choices: Choice[]; busy: boolean; onSync: () => void; onChoose: (c: Choice, theirs: boolean) => void };

export function SyncBar({ changed, conflict, news, choices, busy, onSync, onChoose }: SyncBarProps) {
  const n = changed.length;
  return (
    <>
      {(n > 0 || conflict) && (
        <Notice tone="warning" title={n > 0 ? `${n} ${n === 1 ? "value" : "values"} changed since you opened this` : "These answers changed elsewhere"}>
          <Group gap="sm">
            <Text size="sm">{n > 0 ? `${changed.map((c) => c.label).join(", ")}. ` : ""}Sync to see what is saved now. What you typed stays.</Text>
            <Button size="compact-sm" loading={busy} onClick={onSync}>
              Sync
            </Button>
          </Group>
        </Notice>
      )}
      {choices.map((c) => (
        <Stack key={c.field} gap={4} role="group" aria-label={`Choose ${c.label}`}>
          <Text size="sm">
            {c.label}: you have <Value of={c} value={c.mine} />, and <Value of={c} value={c.theirs} /> was saved ({by(c)}).
          </Text>
          <Group gap="xs">
            <Button size="compact-sm" variant="default" onClick={() => onChoose(c, false)}>
              Keep mine
            </Button>
            <Button size="compact-sm" variant="default" onClick={() => onChoose(c, true)}>
              Use the saved one
            </Button>
          </Group>
        </Stack>
      ))}
      <Stack gap={2} role="status" aria-label="Synced" style={news.length > 0 ? undefined : UNSEEN}>
        {news.map((c) => (
          <Text key={c.field} size="sm">
            {c.label} is now <Value of={c} value={c.now} /> (was <Value of={c} value={c.was} />; {by(c)})
          </Text>
        ))}
      </Stack>
    </>
  );
}
