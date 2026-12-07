// Field types of S3-55 that take more than one Mantine input: a date range, an address and a rating. Each draws a
// compiled field's value and changes it through `onChange`, like the renderers in FieldTypes.
import { Anchor, Group, Input, Rating, Select, SimpleGrid, TextInput, VisuallyHidden } from "@mantine/core";
import { useId, type FocusEventHandler, type ReactNode } from "react";
import { composeAddress, rangeLength, type Address } from "./format";
import type { FieldSchema } from "./validate";

type Common = { label: string; withAsterisk: boolean; error?: ReactNode; readOnly: boolean; onFocus?: FocusEventHandler; onBlur?: FocusEventHandler };

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown) => (typeof v === "string" ? v : "");

/** Two dates, from and to, as `{from, to}` (YYYY-MM-DD); both empty leaves the field unanswered. The form and the API
 * check the end isn't before the start; the length shows once both are set. */
export function DateRangeField({ value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur }: Common & { value: unknown; onChange: (v: { from?: string; to?: string } | undefined) => void }) {
  const id = useId();
  const range = isObject(value) ? { from: str(value.from), to: str(value.to) } : { from: "", to: "" };
  const set = (part: "from" | "to", v: string) => {
    const next = { ...range, [part]: v };
    const kept = Object.fromEntries(Object.entries(next).filter(([, d]) => d));
    onChange(Object.keys(kept).length > 0 ? kept : undefined);
  };
  const length = range.from && range.to ? rangeLength(range.from, range.to) : null;
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-range`} labelElement="div" description={length ?? undefined} inputWrapperOrder={["label", "input", "description", "error"]}>
      <Group role="group" aria-labelledby={`${id}-range-label`} grow gap="sm" mt={4} align="flex-start">
        {(["from", "to"] as const).map((part) => (
          <TextInput
            key={part}
            type="date"
            label={part === "from" ? "From" : "To"}
            size="sm"
            value={range[part]}
            readOnly={readOnly}
            error={!!error}
            onFocus={onFocus}
            onBlur={onBlur}
            onChange={(e) => set(part, e.currentTarget.value)}
            {...(readOnly && { variant: "filled" })}
          />
        ))}
      </Group>
    </Input.Wrapper>
  );
}

const PARTS = ["line1", "line2", "city", "state", "pin"] as const;

/** An Indian address: line 1, line 2, city, state (the field's list of states and union territories) and PIN code. The
 * value keeps the one-line `text` they make, which stays required, and any `lat`/`lng` it had. An address stored as
 * `{text}` alone (before S3-55) shows that text in line 1. */
export function AddressField({ field, value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur }: Common & { field: FieldSchema; value: unknown; onChange: (v: Address | undefined) => void }) {
  const id = useId();
  const stored: Address = isObject(value) ? (value as Address) : {};
  const hasParts = PARTS.some((p) => stored[p]);
  const shown: Record<(typeof PARTS)[number], string> = { line1: hasParts ? str(stored.line1) : str(stored.text), line2: str(stored.line2), city: str(stored.city), state: str(stored.state), pin: str(stored.pin) };
  const states = ((field.properties as Record<string, { enum?: string[] }> | undefined)?.state?.enum ?? []).map(String);
  const set = (part: (typeof PARTS)[number], v: string) => {
    const next = { ...shown, [part]: v.trim() === "" ? "" : v };
    const filled = Object.fromEntries(Object.entries(next).filter(([, s]) => s.trim()));
    if (Object.keys(filled).length === 0) return onChange(undefined);
    const where = { ...(stored.lat !== undefined && { lat: stored.lat }), ...(stored.lng !== undefined && { lng: stored.lng }) };
    onChange({ ...where, ...filled, text: composeAddress(filled) });
  };
  const input = { size: "sm" as const, readOnly, error: !!error, onFocus, onBlur, ...(readOnly && { variant: "filled" as const }) };
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-address`} labelElement="div">
      <SimpleGrid role="group" aria-labelledby={`${id}-address-label`} cols={{ base: 1, sm: 2 }} spacing="sm" mt={4}>
        <TextInput {...input} label="Line 1" value={shown.line1} onChange={(e) => set("line1", e.currentTarget.value)} />
        <TextInput {...input} label="Line 2" value={shown.line2} onChange={(e) => set("line2", e.currentTarget.value)} />
        <TextInput {...input} label="City" value={shown.city} onChange={(e) => set("city", e.currentTarget.value)} />
        <Select {...input} label="State" data={states} searchable clearable value={shown.state || null} onChange={(v) => set("state", v ?? "")} />
        <TextInput {...input} label="PIN code" inputMode="numeric" maxLength={6} value={shown.pin} onChange={(e) => set("pin", e.currentTarget.value.replace(/\D/g, ""))} />
      </SimpleGrid>
    </Input.Wrapper>
  );
}

/** One to five stars; an answered optional rating can be cleared. */
export function RatingField({ value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur }: Common & { value: unknown; onChange: (v: number | undefined) => void }) {
  const id = useId();
  const stars = typeof value === "number" ? value : 0;
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-rating`} labelElement="div">
      <Group gap="sm" mt={4} role="group" aria-labelledby={`${id}-rating-label`} onFocus={onFocus} onBlur={onBlur}>
        {/* read-only, Mantine draws the stars without inputs: the number is said in words */}
        <Rating count={5} value={stars} readOnly={readOnly} onChange={(v) => onChange(v || undefined)} getSymbolLabel={(n) => `${n} of 5`} aria-hidden={readOnly || undefined} />
        {readOnly && <VisuallyHidden>{stars ? `${stars} of 5` : "Not rated"}</VisuallyHidden>}
        {!readOnly && !withAsterisk && stars > 0 && (
          <Anchor component="button" type="button" size="xs" onClick={() => onChange(undefined)}>
            Clear
          </Anchor>
        )}
      </Group>
    </Input.Wrapper>
  );
}
