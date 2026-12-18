// Field types of S3-55 that load with the first form placing one: a date and a date range (@mantine/dates, kept out
// of the initial JS), an address and a rating. Each draws a
// compiled field's value and changes it through `onChange`, like the renderers in FieldTypes.
import { Anchor, Group, Input, Rating, Select, SimpleGrid, TextInput, VisuallyHidden, useMatches } from "@mantine/core";
import { DatePickerInput } from "@mantine/dates";
import "@mantine/dates/styles.css";
import { useId, useState, type FocusEventHandler, type ReactNode } from "react";
import { composeAddress, rangeLength, type Address } from "./format";
import type { FieldSchema } from "./validate";

type Common = { label: string; withAsterisk: boolean; error?: ReactNode; readOnly: boolean; onFocus?: FocusEventHandler; onBlur?: FocusEventHandler; /** The field's help, announced with it. */ description?: ReactNode };
/** The dates a picker offers, as YYYY-MM-DD (the field's `min_date`/`max_date` now); null for no bound. */
type Bounds = { minDate?: string | null; maxDate?: string | null };

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown) => (typeof v === "string" ? v : "");

/** Names for the picker's controls, which Mantine leaves unnamed: a screen reader says these (and tests find them). */
const ARIA = {
  monthLevelControl: "Pick a month",
  yearLevelControl: "Pick a year",
  nextMonth: "Next month",
  previousMonth: "Previous month",
  nextYear: "Next year",
  previousYear: "Previous year",
  nextDecade: "Next decade",
  previousDecade: "Previous decade",
};

/** A date picker's shared props (S3-55): a modal at phone width, a popover from `sm` up; dates read "1 Apr 2027". */
function usePicker({ label, withAsterisk, error, readOnly, onFocus, onBlur, description, minDate, maxDate }: Common & Bounds) {
  const dropdownType = useMatches<"modal" | "popover">({ base: "modal", sm: "popover" });
  return {
    label,
    withAsterisk,
    error,
    readOnly,
    onFocus,
    onBlur,
    description,
    descriptionProps: { component: "div" },
    inputWrapperOrder: ["label", "input", "description", "error"] as ("label" | "input" | "description" | "error")[],
    dropdownType,
    ariaLabels: ARIA,
    valueFormat: "D MMM YYYY",
    clearable: !readOnly && !withAsterisk,
    clearButtonProps: { "aria-label": `Clear ${label}` },
    minDate: minDate ?? undefined,
    maxDate: maxDate ?? undefined,
    ...(readOnly && { variant: "filled" as const }),
  };
}

/** One date, stored as YYYY-MM-DD (Mantine's DatePickerInput takes and gives that string); cleared, "". */
export function DateField({ value, onChange, ...rest }: Common & Bounds & { value: unknown; onChange: (v: string) => void }) {
  return <DatePickerInput {...usePicker(rest)} value={str(value) || null} onChange={(v) => onChange(v ?? "")} />;
}

/** Two dates, from and to, as `{from, to}` (YYYY-MM-DD), picked in one range picker; none leaves the field unanswered.
 * The form and the API check the end isn't before the start; the length shows once both are set. */
export function DateRangeField({ value, onChange, description, ...rest }: Common & Bounds & { value: unknown; onChange: (v: { from?: string; to?: string } | undefined) => void }) {
  const range = isObject(value) ? { from: str(value.from), to: str(value.to) } : { from: "", to: "" };
  const set = ([from, to]: [string | null, string | null]) => {
    const kept = { ...(from && { from }), ...(to && { to }) };
    onChange(Object.keys(kept).length > 0 ? kept : undefined);
  };
  const length = range.from && range.to ? rangeLength(range.from, range.to) : null;
  const shown = (
    <>
      {description}
      {length}
    </>
  );
  return <DatePickerInput type="range" allowSingleDateInRange {...usePicker({ ...rest, description: description || length ? shown : undefined })} value={[range.from || null, range.to || null]} onChange={set} />;
}

const PARTS = ["line1", "line2", "city", "state", "pin"] as const;

/** An address as the client's country writes it: line 1, line 2, city, its region (a list when the compiled schema
 * names one: India's states, the UAE's emirates) and postal code, each labelled from the schema (`zm_schema.countries`:
 * "State" and "PIN code" for India). The value keeps the one-line `text` they make, which stays required, and any `lat`/`lng` it had. An address stored as
 * `{text}` alone (before S3-55) shows that text in line 1. */
export function AddressField(props: Common & { field: FieldSchema; value: unknown; onChange: (v: Address | undefined) => void }) {
  // a form compiled before S3-55 (a running case keeps its release's forms) takes only `{text, lat, lng}`
  const parts = (props.field.properties as Record<string, unknown> | undefined)?.line1 !== undefined;
  return parts ? <AddressParts {...props} /> : <AddressText {...props} />;
}

/** The `lat`/`lng` an address came with, kept while it is edited: clearing the text on the way to a new one doesn't
 * lose them. */
function usePlace(value: unknown): Address {
  const [where] = useState<Address>(() => {
    const v: Address = isObject(value) ? (value as Address) : {};
    return { ...(v.lat !== undefined && { lat: v.lat }), ...(v.lng !== undefined && { lng: v.lng }) };
  });
  return where;
}

/** An address on a form compiled before its parts: one line of text, keeping any `lat`/`lng` it had. */
function AddressText({ value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur, description }: Common & { value: unknown; onChange: (v: Address | undefined) => void }) {
  const stored: Address = isObject(value) ? (value as Address) : {};
  const where = usePlace(value);
  const set = (text: string) => onChange(text.trim() ? { ...where, text } : undefined);
  return (
    <TextInput
      label={label}
      withAsterisk={withAsterisk}
      error={error}
      readOnly={readOnly}
      onFocus={onFocus}
      onBlur={onBlur}
      description={description} descriptionProps={{ component: "div" }} inputWrapperOrder={["label", "input", "description", "error"]}
      value={str(stored.text)}
      onChange={(e) => set(e.currentTarget.value)}
      {...(readOnly && { variant: "filled" })}
    />
  );
}

function AddressParts({ field, value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur, description }: Common & { field: FieldSchema; value: unknown; onChange: (v: Address | undefined) => void }) {
  const id = useId();
  const stored: Address = isObject(value) ? (value as Address) : {};
  const where = usePlace(value);
  const hasParts = PARTS.some((p) => stored[p]);
  const shown: Record<(typeof PARTS)[number], string> = { line1: hasParts ? str(stored.line1) : str(stored.text), line2: str(stored.line2), city: str(stored.city), state: str(stored.state), pin: str(stored.pin) };
  const props = (field.properties ?? {}) as Record<string, { enum?: string[]; title?: string; "x-zm-numeric"?: boolean }>;
  const regions = (props.state?.enum ?? []).map(String);
  // a form compiled before countries names neither: it was India's
  const regionLabel = props.state?.title ?? "State";
  const postalLabel = props.pin?.title ?? "PIN code";
  const numeric = props.pin?.["x-zm-numeric"] ?? props.pin?.title === undefined;
  const set = (part: (typeof PARTS)[number], v: string) => {
    const next = { ...shown, [part]: v.trim() === "" ? "" : v };
    const filled = Object.fromEntries(Object.entries(next).filter(([, s]) => s.trim()));
    if (Object.keys(filled).length === 0) return onChange(undefined);
    onChange({ ...where, ...filled, text: composeAddress(filled) });
  };
  const input = { size: "sm" as const, readOnly, error: !!error, onFocus, onBlur, ...(readOnly && { variant: "filled" as const }) };
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-address`} labelElement="div" description={description} descriptionProps={{ component: "div" }} inputWrapperOrder={["label", "input", "description", "error"]}>
      <SimpleGrid role="group" aria-labelledby={`${id}-address-label`} aria-describedby={description ? `${id}-address-description` : undefined} cols={{ base: 1, sm: 2 }} spacing="sm" mt={4}>
        <TextInput {...input} label="Line 1" value={shown.line1} onChange={(e) => set("line1", e.currentTarget.value)} />
        <TextInput {...input} label="Line 2" value={shown.line2} onChange={(e) => set("line2", e.currentTarget.value)} />
        <TextInput {...input} label="City" value={shown.city} onChange={(e) => set("city", e.currentTarget.value)} />
        {regions.length > 0 ? (
          <Select {...input} label={regionLabel} data={regions} searchable clearable value={shown.state || null} onChange={(v) => set("state", v ?? "")} />
        ) : (
          <TextInput {...input} label={regionLabel} value={shown.state} onChange={(e) => set("state", e.currentTarget.value)} />
        )}
        {numeric ? (
          <TextInput {...input} label={postalLabel} inputMode="numeric" maxLength={6} value={shown.pin} onChange={(e) => set("pin", e.currentTarget.value.replace(/\D/g, ""))} />
        ) : (
          <TextInput {...input} label={postalLabel} maxLength={12} value={shown.pin} onChange={(e) => set("pin", e.currentTarget.value)} />
        )}
      </SimpleGrid>
    </Input.Wrapper>
  );
}

/** One to five stars; an answered optional rating can be cleared. */
export function RatingField({ value, onChange, label, withAsterisk, error, readOnly, onFocus, onBlur, description }: Common & { value: unknown; onChange: (v: number | undefined) => void }) {
  const id = useId();
  const stars = typeof value === "number" ? value : 0;
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-rating`} labelElement="div" description={description} descriptionProps={{ component: "div" }} inputWrapperOrder={["label", "input", "description", "error"]}>
      <Group gap="sm" mt={4} role="group" aria-labelledby={`${id}-rating-label`} aria-describedby={description ? `${id}-rating-description` : undefined} onFocus={onFocus} onBlur={onBlur}>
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
