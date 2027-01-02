import { Alert, Anchor, Box, Button, CloseButton, Fieldset, Grid, Group, Input, MultiSelect, NumberInput, Paper, Radio, Select, SimpleGrid, Skeleton, Stack, Text, TextInput, Textarea, Title, type MultiSelectProps, type SelectProps, type TextInputProps } from "@mantine/core";
import { useForm, type UseFormReturnType } from "@mantine/form";
import { numberFormat } from "@zm/ui";
import { Suspense, lazy, useEffect, useId, useImperativeHandle, useRef, useState, type FocusEvent, type ReactNode, type Ref } from "react";
import { ApprovalBar, RejectButton, type ApprovalChoices } from "./ApprovalBar";
import { CurrencyInput, describedBy } from "./CurrencyInput";
import { ChecklistField, ComputedField, LineItemsField, startingRows, untouchedRowsDropped } from "./FieldTypes";
import { addressText, rangeText, typedText, unitWord, type Address } from "./format";
import { Guidance } from "./Guidance";
import { ListSelectField, LookupField, type LoadPicks } from "./LookupField";
// date, date range (@mantine/dates), address and rating load with the first form that places one (S3-55): the client
// app's initial JS stays within its budget (apps/web check-build)
const more = () => import("./MoreFieldTypes");
const DateField = lazy(() => more().then((m) => ({ default: m.DateField })));
const DateRangeField = lazy(() => more().then((m) => ({ default: m.DateRangeField })));
const RatingField = lazy(() => more().then((m) => ({ default: m.RatingField })));
const AddressField = lazy(() => more().then((m) => ({ default: m.AddressField })));
import { withComputed } from "./formula";
import { FileSlot, FileVersions, isDocument, type DocumentRule, type DocumentValue, type FileApi } from "./FileSlot";
import { dateBounds, fillTargets, formErrors, hiddenFields, regionsTyped, requiredNow, visibleValues, type FieldError, type FieldSchema, type FormSchema, type FormSection } from "./validate";

type Values = Record<string, unknown>;

/** An open form's answers, for values that arrive while it is being filled: the rest of it stays as typed. */
export type FormHandle = { values: () => Values; set: (values: Values) => void; uploading: () => boolean };

export type ZmFormProps = {
  handle?: Ref<FormHandle>;
  schema: FormSchema;
  layout: FormSection[];
  /** Initial values (read once: key the form by task id). */
  values?: Values;
  readOnly?: boolean;
  /** The flow's `case_label`, e.g. "Site": titles the panel of `x-zm-show` values. */
  caseLabel?: string;
  /** The `x-zm-show` values with their labels, keyed by field; with its field's type, a value reads as that type does
   * (a currency in the client's, issue 338), and with its unit, "1,200 sq ft" (issue 339). */
  caseData?: Record<string, { label: string; value: unknown; type?: string; unit?: string }>;
  /** Earlier steps' values that this form's formulas (issue 475) and limits (issue 480) read: the task detail's `given`; not part of the answers. */
  given?: Values;
  /** Gets values that passed the schema (unanswered fields left out), and a rejection's reason on an approval step;
   * resolves with the API's 422 errors, if any. */
  onSubmit: (values: Values, extra?: { reason?: string }) => Promise<FieldError[] | undefined> | Promise<void>;
  /** Each time an answer changes: the form as it stands and as it was before, unchecked, numbers as numbers (issue 478's
   * saved answers). The first call's `before` is what the form opened with. */
  onChange?: (values: Values, before: Values) => void;
  /** On an approval step (task detail's `approval`, S2-11): its outcomes draw as the ApprovalBar, with these reasons. */
  approval?: ApprovalChoices;
  /** How `document` fields upload and list their files (#51); without it they say uploads aren't available. */
  files?: FileApi;
  /** Who a `user` field may pick (`GET /app/fields/{field}/people`), given what the form holds of the case's region when the
   * field is limited to it (`regionsTyped`, issue 508); keep it stable (useCallback). Without it the picker is disabled. */
  loadPeople?: (field: string, typed?: string[]) => Promise<People>;
  /** What a `lookup` field (or a select whose options come from a list) may pick on this form (`GET
   * /app/lookups/{form}/{field}`, S3-56); keep it stable (useCallback). Without it those fields can't search. */
  loadPicks?: LoadPicks;
  /** Whether another case already holds a unique value on this form (`POST /app/unique-check`, issue 481), given the unique
   * fields filled so far. Asked as the person leaves one; a failed check says nothing, as submitting checks again. */
  checkUnique?: (values: Values) => Promise<UniqueClash[]>;
  /** The submit button's label (default "Submit"); an approval step's buttons are its outcomes. */
  submitLabel?: string;
  /** A colleague's answer (issue 554), which may be part of the form: no field is required and the decision isn't theirs;
   * with `only`, the other fields are read-only. Only what they changed, or saved before (`mine`), is checked and sent. */
  partial?: { only?: string[] | null; mine?: string[] };
};

/** A unique value another case holds: `refused`, or an approver may accept it. */
export type UniqueClash = { fields: string[]; message: string; refused: boolean };

export type Person = { id: string; name: string; email: string };
/** Whose active members a `user` field may pick (a department, "Design or CFO"; null: anyone active, or by region alone),
 * them by name, and the label of the region field the list still needs, if one is empty (issue 508). */
export type People = { department: string | null; people: Person[]; waits_for?: string | null };

// ponytail: reject-type by outcome id (the compiler's and both templates' id); flag it in x-zm-options if others appear.
const isReject = (id: string) => id === "reject";

const answered = (values: Values) => Object.fromEntries(Object.entries(values).filter(([, v]) => v !== "" && v !== null && v !== undefined));

/** NumberInput keeps in-between input ("1.", "0.50", "-") as a string; a lone "-" stays one for Ajv to report. */
const withNumbers = (props: FormSchema["properties"], values: Values) =>
  Object.fromEntries(Object.entries(values).map(([k, v]) => [k, typeof v === "string" && v !== "" && props[k]?.type === "number" && Number.isFinite(Number(v)) ? Number(v) : v]));

/** `/field/sub` → `field` */
const fieldOf = (path: string) => (path.split("/")[1] ?? "").replaceAll("~1", "/").replaceAll("~0", "~");

/** A stored value as text, by the shapes the compiler gives values: a document's or a user's `name`, an address's
 * `text`, a date range, line items, lists. Never raw JSON: any other shape is a neutral placeholder. */
function display(v: unknown): string {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (typeof v === "number") return numberFormat().format(v);
  if (Array.isArray(v)) return v.map(display).join(", ");
  if (typeof v !== "object") return String(v);
  const o = v as Record<string, unknown>;
  if (typeof o.name === "string") return o.name;
  if (typeof o.id === "string" && "label" in o) return typeof o.label === "string" && o.label ? o.label : o.id; // a lookup's pick (S3-56)
  if (typeof o.text === "string") return addressText(o as Address);
  if (typeof o.label === "string") return `${o.label}: ${display(o.amount)}`;
  if (typeof o.from === "string" && typeof o.to === "string") return rangeText(o);
  const answers = Object.values(o);
  if (answers.length > 0 && answers.every((a) => a === "yes" || a === "no" || a === "na")) {
    // a checklist: how many items got each answer
    const count = (a: string) => answers.filter((x) => x === a).length;
    return [`${count("yes")} yes`, `${count("no")} no`, ...(count("na") ? [`${count("na")} N/A`] : [])].join(" · ");
  }
  return "Not shown in the app yet";
}

/** A stored value as a read-only input's text; empty (so the placeholder shows) when there is none. */
function stored(v: unknown): string {
  const shown = display(v);
  return shown === "—" ? "" : shown;
}

/** Read-only, not disabled: a failed submit can focus it, so its error is announced. */
const fixed = { readOnly: true, variant: "filled" } as const;

/** A type this version of the app doesn't know (every workflow.json type is drawn since S3-55): a read-only input
 * showing any stored value, so a required one still shows its asterisk and its error. */
function Unsupported({ name, type, ...input }: TextInputProps & { name: string; type: string }) {
  useEffect(() => {
    if (import.meta.env.DEV) console.warn(`@zm/forms: ${name} is a ${type} field, unsupported in v1`);
  }, [name, type]);
  return <TextInput {...input} {...fixed} placeholder="Not available in the app yet" />;
}

/** A `user` field's value: an id, or `{id, name}` as the API's read-only answers give one. */
function personOf(value: unknown): { id: string; name?: string } | null {
  if (typeof value === "string") return value ? { id: value } : null;
  if (value && typeof value === "object" && "id" in value && typeof value.id === "string") {
    return { id: value.id, name: "name" in value && typeof value.name === "string" ? value.name : undefined };
  }
  return null;
}

const NOTHING: string[] = [];

/** A `user` field: a searchable list from `load`, fetched once per field, and again when the case's region changes on the
 * form and limits it (`typed`, issue 508); disabled without one. Each option shows
 * the person's email under their name (two people may share one). The value it holds always shows, by its name when
 * known; loading, a failed load (with Try again) and an empty list each say so. */
function PersonPicker({ name, load, typed = NOTHING, value, editable, multiple = false, ...props }: Omit<SelectProps, "value" | "onChange"> & { name: string; load?: ZmFormProps["loadPeople"]; typed?: string[]; value: unknown; editable: boolean; multiple?: boolean; onChange: (v: string | string[] | null) => void }) {
  const [attempt, setAttempt] = useState(0);
  // what a load gave (null when it failed), kept with what it answers: a new
  // loader, a retry or another region makes it stale, so the list and the failure reset without a setState here
  const [loaded, setLoaded] = useState<{ load: unknown; asked: string; found: People | null } | null>(null);
  const regions = JSON.stringify(typed);
  const asked = `${attempt} ${regions}`;
  useEffect(() => {
    if (!load) return;
    let live = true;
    const now = JSON.parse(regions) as string[];
    (now.length ? load(name, now) : load(name)).then(
      (found) => {
        if (live) setLoaded({ load, asked, found });
      },
      () => {
        if (live) setLoaded({ load, asked, found: null });
      },
    );
    return () => {
      live = false;
    };
  }, [load, name, asked, regions]);
  const settled = loaded && loaded.load === load && loaded.asked === asked ? loaded : null;
  const found = settled?.found ?? null;
  const failed = settled !== null && found === null;
  const nobody = found?.waits_for
    ? `Fill in ${found.waits_for} to see ${found.people.length ? "everyone" : "who"} you can pick.`
    : found?.people.length === 0
      ? `No one${found.department ? ` in ${found.department}` : ""} can be picked yet. Ask your client admin to add someone.`
      : undefined;
  const emails = new Map(found?.people.map((p) => [p.id, p.email]));
  const data = (found?.people ?? []).map((p) => ({ value: p.id, label: p.name }));
  // a `multiple` field holds a list of people; a single one holds one
  const picked = multiple ? (Array.isArray(value) ? value : []).flatMap((v) => personOf(v) ?? []) : (personOf(value) ?? []);
  const current = (Array.isArray(picked) ? picked : [picked])[0] ?? null;
  for (const p of Array.isArray(picked) ? picked : [picked]) {
    if (!data.some((o) => o.value === p.id)) {
      data.unshift({ value: p.id, label: p.name ?? (found ? "Someone no longer on the list" : "Someone picked earlier") });
    }
  }
  const loadError = failed && (
    <>
      Couldn't load the people to pick from.{" "}
      <Anchor component="button" type="button" size="xs" onClick={() => setAttempt((n) => n + 1)}>
        Try again
      </Anchor>
    </>
  );
  const renderOption: SelectProps["renderOption"] = ({ option }) => (
    <div>
      <Text size="sm">{option.label}</Text>
      {emails.has(option.value) && (
        <Text size="xs" c="dimmed">
          {emails.get(option.value)}
        </Text>
      )}
    </div>
  );
  if (multiple) {
    const { onChange, ...rest } = props;
    return (
      <MultiSelect
        {...(rest as Omit<MultiSelectProps, "value" | "onChange" | "data">)}
        value={(Array.isArray(picked) ? picked : [picked]).map((p) => p.id)}
        onChange={(v) => onChange(v)}
        error={loadError ? <>{props.error && <>{props.error}. </>}{loadError}</> : props.error}
        description={editable && !load ? "Can't load people here" : nobody}
        searchable
        clearable
        disabled={!load}
        nothingFoundMessage={load && !settled ? "Loading people…" : failed ? "Couldn't load the people to pick from" : (nobody ?? "Nobody by that name")}
        renderOption={renderOption}
        data={data}
      />
    );
  }
  return (
    <Select
      {...props}
      onChange={(v) => props.onChange(v)}
      value={current?.id ?? null}
      error={loadError ? <>{props.error && <>{props.error}. </>}{loadError}</> : props.error}
      description={editable && !load ? "Can't load people here" : nobody}
      searchable
      clearable
      disabled={!load}
      nothingFoundMessage={load && !settled ? "Loading people…" : failed ? "Couldn't load the people to pick from" : (nobody ?? "Nobody by that name")}
      renderOption={renderOption}
      data={data}
    />
  );
}

/** A document slot that takes several files (issue 221: `min_files`, `max_files`): the files so far, each removable, and a slot for the next. */
function FileList({ name, label, rule, value, now, onChange, error, required, readOnly, files, onUploading }: { name: string; label: string; rule: DocumentRule & { min_files?: number; max_files?: number }; value: unknown; now: () => unknown; onChange: (v: DocumentValue[]) => void; error?: ReactNode; required: boolean; readOnly: boolean; files?: FileApi; onUploading?: (uploading: boolean) => void }) {
  const filesIn = (v: unknown) => (Array.isArray(v) ? v.filter(isDocument) : []);
  const list = filesIn(value);
  const full = rule.max_files !== undefined && list.length >= rule.max_files;
  const counts = [rule.min_files && `at least ${rule.min_files}`, rule.max_files && `at most ${rule.max_files}`].filter(Boolean).join(", ");
  return (
    <Input.Wrapper label={label} withAsterisk={required} error={error} description={counts ? `${list.length} added: ${counts}` : undefined}>
      <Stack gap={4} mt={4}>
        {list.map((d, i) => (
          <Group key={d.key} gap="xs" wrap="nowrap">
            <Text size="sm">{d.name}</Text>
            {!readOnly && <CloseButton size="sm" aria-label={`Remove ${d.name}`} onClick={() => onChange(list.filter((_, j) => j !== i))} />}
          </Group>
        ))}
        {!full && !readOnly && (
          <FileSlot name={name} label="Add a file" rule={rule} value={null} onChange={(v) => v && onChange([...filesIn(now()), v]) /* the list may have changed while it uploaded */} files={files} onUploading={onUploading} />
        )}
      </Stack>
    </Input.Wrapper>
  );
}

/** The types whose input announces its help as its description (aria-describedby); the others draw it under the field. */
const DESCRIBED = new Set(["text", "date", "date_range", "rating", "address", "textarea", "number", "currency", "percent", "select", "multi_select", "yes_no"]);

function Field({ name, field, form, required, readOnly, files, onUploading, loadPeople, typed, loadPicks, derived }: { name: string; field: FieldSchema; form: UseFormReturnType<Values>; required: boolean; readOnly: boolean; files?: FileApi; onUploading?: (uploading: boolean) => void; loadPeople?: ZmFormProps["loadPeople"]; typed?: string[]; loadPicks?: LoadPicks; derived?: Values }) {
  const { value, onChange, error, onFocus, onBlur } = form.getInputProps(name);
  const type = field["x-zm-type"] ?? "text";
  const locked = field.readOnly === true; // from an earlier step (issue 475)
  const common = { label: field.title ?? name, withAsterisk: required, error, readOnly, onFocus, onBlur, ...(locked && { variant: "filled" }) };
  // help under a Mantine input is its description, so it is announced with it (aria-describedby); the form draws it
  // under the input for the other types (S3-55)
  const help = typeof field.description === "string" && field.description ? field.description : locked && type !== "computed" ? "From an earlier step" : null;
  const description = help ? <Guidance text={help} /> : undefined;
  const described = description
    ? { description, descriptionProps: { component: "div" }, inputWrapperOrder: ["label", "input", "description", "error"] as ("label" | "input" | "description" | "error")[] }
    : {};
  const text = typeof value === "string" ? value : "";
  const numeric = typeof value === "number" || typeof value === "string" ? value : "";
  if ((type === "select" || type === "multi_select") && field["x-zm-options-from"]) {
    return <ListSelectField {...common} {...described} name={name} multiple={type === "multi_select"} load={readOnly ? undefined : loadPicks} editable={!readOnly} value={value} onChange={onChange} />;
  }
  switch (type) {
    case "text":
      return <TextInput {...common} {...described} value={text} onChange={onChange} />;
    case "lookup":
      return <LookupField {...common} {...described} name={name} load={readOnly ? undefined : loadPicks} editable={!readOnly} value={value} onChange={onChange} />;
    case "date":
      return (
        <Suspense fallback={<Skeleton h={36} />}>
          <DateField {...common} description={description} {...dateBounds(field, derived ?? {})} value={value} onChange={onChange} />
        </Suspense>
      );
    case "textarea":
      return <Textarea {...common} {...described} autosize minRows={3} value={text} onChange={onChange} />;
    case "currency":
      // takes 25 L / 2.5 cr and says the amount in words after the help (issue 338); the value stays rupees
      return <CurrencyInput {...common} help={description} value={numeric} onChange={onChange} />;
    case "number":
    case "percent": {
      // a percent is stored as the number shown: 12.5 means 12.5 % (S3-55); a unit is said under the box and after the
      // number, "1,200 sq ft" (issue 339), and the value stays the number
      const unit = type === "number" ? field["x-zm-unit"] : undefined;
      if (!unit) return <NumberInput {...common} {...described} value={numeric} onChange={onChange} {...(type === "percent" && { suffix: " %" })} />;
      return <NumberInput {...common} {...describedBy(description, `Unit: ${unitWord(unit, 2)}`)} value={numeric} onChange={onChange} suffix={` ${unitWord(unit, Number(numeric))}`} thousandSeparator="," thousandsGroupStyle="lakh" />;
    }
    case "select":
      return <Select {...common} {...described} clearable data={(field["x-zm-options"] ?? []).map((o) => ({ value: o.id, label: o.label }))} value={text || null} onChange={onChange} />;
    case "multi_select":
      return (
        <MultiSelect
          {...common}
          {...described}
          searchable
          clearable={!readOnly}
          data={(field["x-zm-options"] ?? []).map((o) => ({ value: o.id, label: o.label }))}
          value={Array.isArray(value) ? value.map(String) : []}
          onChange={onChange}
        />
      );
    case "date_range":
      return (
        <Suspense fallback={<Skeleton h={36} />}>
          <DateRangeField {...common} description={description} value={value} onChange={onChange} />
        </Suspense>
      );
    case "rating":
      return (
        <Suspense fallback={<Skeleton h={36} />}>
          <RatingField {...common} description={description} value={value} onChange={onChange} />
        </Suspense>
      );
    case "address":
      return (
        <Suspense fallback={<Skeleton h={36} />}>
          <AddressField {...common} description={description} field={field} value={value} onChange={onChange} />
        </Suspense>
      );
    case "yes_no":
      return (
        <Radio.Group {...common} {...described} value={value === true ? "yes" : value === false ? "no" : null} onChange={(v) => onChange(v === "yes")}>
          <Group mt={4}>
            <Radio value="yes" label="Yes" />
            <Radio value="no" label="No" />
          </Group>
        </Radio.Group>
      );
    case "user":
      return <PersonPicker {...common} multiple={field["x-zm-multiple"] === true} name={name} load={readOnly ? undefined : loadPeople} typed={typed} editable={!readOnly} value={value} onChange={onChange} />;
    case "checklist":
      return <ChecklistField {...common} field={field} value={value} onChange={onChange} />;
    case "line_items": {
      // a row's error shows at its box, not over the table; a change to the table clears `error`, and them with it
      const cells = Object.entries(error ? form.errors : {}).filter(([path]) => /^\d+\/(label|amount)$/.test(path.replace(`/${name}/`, "")));
      const cellErrors = Object.fromEntries(cells.map(([path, message]) => [path.replace(`/${name}/`, ""), message]));
      return <LineItemsField {...common} error={cells.length ? form.errors[`/${name}`] : error} cellErrors={cellErrors} value={value} onChange={onChange} />;
    }
    case "computed":
      return <ComputedField {...common} value={derived?.[name]} unit={field["x-zm-unit"]} />;
    case "document":
      if (field.type === "array")
        return (
          <FileList
            name={name}
            label={common.label}
            rule={field["x-zm-document"] as DocumentRule}
            value={value}
            now={() => form.getValues()[name]}
            onChange={onChange}
            error={error}
            required={required}
            readOnly={readOnly}
            files={files}
            onUploading={onUploading}
          />
        );
      return (
        <FileSlot
          name={name}
          label={common.label}
          rule={field["x-zm-document"] as DocumentRule}
          value={value}
          onChange={onChange}
          error={error}
          withAsterisk={required}
          readOnly={readOnly}
          files={files}
          onUploading={onUploading}
        />
      );
    default:
      return <Unsupported {...common} name={name} type={type} value={stored(value)} />;
  }
}

/** A compiled form (#19): sections → rows → a 12-column grid (one column on phones), outcomes as buttons, Ajv checks before `onSubmit`. */
export function ZmForm({ schema, layout, values = {}, readOnly = false, caseLabel = "Case", caseData, given, onSubmit, onChange, files, loadPeople, loadPicks, checkUnique, approval, submitLabel = "Submit", partial, handle }: ZmFormProps) {
  const id = useId();
  const root = useRef<HTMLFormElement>(null);
  // a line items list with no value yet starts from its template rows (a seed comes in `values`, S2-12)
  const form = useForm<Values>({
    initialValues: {
      ...Object.fromEntries(
        Object.entries(schema.properties).flatMap(([k, f]) => {
          const rows = f["x-zm-type"] === "line_items" ? startingRows(f) : undefined;
          return rows ? [[k, rows]] : [];
        }),
      ),
      ...values,
    },
    onValuesChange: (now, before) => onChange?.(withNumbers(schema.properties, now), withNumbers(schema.properties, before)),
  });
  const [uploading, setUploading] = useState(0); // slots with a file on its way: submitting now would leave it out
  useImperativeHandle(handle, () => ({ values: () => withNumbers(schema.properties, form.getValues()), set: (now) => form.setValues(now), uploading: () => uploading > 0 }));
  const [pending, setPending] = useState<string | null>(null);
  // `pending` reaches the DOM a render later; this catches a second Enter/click in the same tick.
  const busy = useRef(false);
  const [formLevel, setFormLevel] = useState<string[]>([]);
  const onUploading = (busy: boolean) => setUploading((n) => n + (busy ? 1 : -1));

  const props = schema.properties;
  const required = new Set(schema.required ?? []);
  const outcomeKey = Object.keys(props).find((k) => props[k]?.["x-zm-type"] === "outcome");
  const commentKey = outcomeKey?.replace(/_outcome$/, "_comment");
  const outcomes = (outcomeKey && props[outcomeKey]?.["x-zm-options"]) || [];
  // every "send back to <step>" (S2-11) reads as one "send back": the hint names the kinds of decision
  const needsComment = [
    ...new Set(
      ((schema.if as { properties?: Record<string, { enum?: string[] }> } | undefined)?.properties?.[outcomeKey ?? ""]?.enum ?? [])
        .map((o) => (o.startsWith("send_back__") ? "send back" : outcomes.find((x) => x.id === o)?.label.toLowerCase()))
        .filter(Boolean),
    ),
  ];
  const laidOut = new Set(layout.flatMap((s) => s.rows.flat().map((c) => c.field)));
  const rendered = new Set([...laidOut, ...(commentKey ? [commentKey] : [])]);
  const show = schema["x-zm-show"] ?? [];
  const info = schema["x-zm-info"] ?? {};
  // computed fields over the form as it stands, after those they read (S2-12). Only the fields this user's form has:
  // one reading a computed field hidden from them shows blank here, while the API stores its value (nothing hidden shows)
  const derived = withComputed(props, { ...given, ...form.getValues() });
  // issue 221: what the form's rules hide and require as it stands (the API checks the same on submit)
  const hidden = hiddenFields(schema, form.getValues());
  const needed = requiredNow(schema, form.getValues(), hidden);
  // a lookup's fill targets (S3-56 review): the API copies the pick's values into them, so they are read-only here
  const filled = fillTargets(schema);

  /** An error's path over `sent` as the form draws it: a table's untouched rows weren't sent, so a row's place may differ. */
  function drawnAt(path: string, sent: Values): string {
    const [, f = "", i, ...rest] = path.split("/");
    const [rows, drawn] = [sent[f], form.getValues()[f]];
    const at = Array.isArray(rows) && Array.isArray(drawn) ? drawn.indexOf(rows[Number(i)]) : -1;
    return at < 0 ? path : ["", f, at, ...rest].join("/");
  }

  function showErrors(errors: FieldError[], sent: Values) {
    const byField: Record<string, string> = {}; // each field's first error, and each error by its own path
    const other: string[] = [];
    for (const e of errors) {
      const f = fieldOf(e.path);
      if (rendered.has(f) && props[f]) {
        byField[f] ??= e.message;
        byField[drawnAt(e.path, sent)] ??= e.message;
      } else other.push(props[f]?.title ? `${props[f].title}: ${e.message}` : e.message);
    }
    form.setErrors(byField);
    setFormLevel(other);
    const first = [...(root.current?.querySelectorAll<HTMLElement>("[data-zm-field]") ?? [])].find((el) => (el.dataset.zmField ?? "") in byField);
    const cell = [...(first?.querySelectorAll<HTMLElement>("[data-zm-cell]") ?? [])].find((el) => `/${first?.dataset.zmField}/${el.dataset.zmCell}` in byField);
    // a document slot that can't upload (unavailable, read-only) has no button: its group takes focus (S3-11)
    (cell ?? first?.querySelector<HTMLElement>("input:not([type=hidden]):not([type=file]), textarea, [data-dates-input], [data-zm-drop] button") ?? first?.querySelector<HTMLElement>("[data-zm-slot]"))?.focus();
  }

  // issue 481: unique values another case holds, by field, as last checked; a refused one is the field's error
  const unique = schema["x-zm-unique"] ?? [];
  const [warned, setWarned] = useState<Record<string, string>>({});
  const refused = useRef<Record<string, string>>({});
  const checks = useRef(0);

  async function leave(field: string) {
    if (!checkUnique || readOnly || !unique.includes(field)) return;
    const seen = () => {
      const now = answered(visibleValues(schema, form.getValues()));
      return withNumbers(props, Object.fromEntries(unique.flatMap((k) => (k in now ? [[k, now[k]]] : []))));
    };
    const values = seen();
    // left blank with nothing said yet: nothing to ask
    if (!(field in values) && Object.keys({ ...refused.current, ...warned }).length === 0) return;
    const mine = ++checks.current;
    const found = Object.keys(values).length === 0 ? [] : await checkUnique(values).catch(() => null);
    // a later check, or typing since, makes this answer stale
    if (found === null || mine !== checks.current || JSON.stringify(seen()) !== JSON.stringify(values)) return;
    const at = (refuse: boolean) => Object.fromEntries(found.filter((c) => c.refused === refuse).flatMap((c) => c.fields.map((f) => [f, c.message])));
    const now = at(true);
    for (const f of Object.keys(refused.current)) if (!(f in now) && form.errors[f] === refused.current[f]) form.clearFieldError(f);
    for (const [f, message] of Object.entries(now)) form.setFieldError(f, message);
    refused.current = now;
    setWarned(at(false));
  }

  async function submit(outcome?: string, reason?: string) {
    if (uploading > 0 || busy.current) return;
    busy.current = true;
    try {
      // everything after `busy` is set runs in here, so `finally` always clears it
      // a field its rule hides is cleared: a stale value never drives a route
      const data = withNumbers(props, answered(visibleValues(schema, { ...form.getValues(), ...(outcomeKey && outcome && { [outcomeKey]: outcome }) })));
      // an optional line items field left as its template rows is unanswered, not a list of blank amounts
      for (const [k, f] of Object.entries(props)) {
        if (f["x-zm-type"] === "line_items" && !required.has(k) && k in data) data[k] = untouchedRowsDropped(f, data[k]);
      }
      for (const [k, v] of Object.entries(data)) if (v === undefined) Reflect.deleteProperty(data, k);
      setFormLevel([]);
      let errors = formErrors(schema, data, undefined, !!partial, withComputed(props, { ...given, ...data }));
      if (partial) {
        // the rest is the owner's, perhaps half typed
        const own = (k: string) => !!partial.mine?.includes(k) || JSON.stringify(data[k]) !== JSON.stringify(values[k]);
        errors = errors.filter((e) => own(e.path.split("/")[1] ?? ""));
        for (const k of Object.keys(data)) if (!own(k)) Reflect.deleteProperty(data, k);
      }
      if (errors.length) return showErrors(errors, data);
      setPending(outcome ?? "submit");
      const server = await (reason === undefined ? onSubmit(data) : onSubmit(data, { reason }));
      if (Array.isArray(server) && server.length) showErrors(server, data);
    } catch {
      setFormLevel(["Something went wrong. Check your connection and try again."]);
    } finally {
      busy.current = false;
      setPending(null);
    }
  }

  return (
    <form
      ref={root}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        if ((!outcomeKey || partial) && !readOnly) void submit();
      }}
    >
      <Stack>
        {show.length > 0 && (
          <Paper withBorder p="md" component="section" aria-labelledby={`${id}-case`}>
            <Title order={3} size="h5" id={`${id}-case`}>
              {caseLabel} data
            </Title>
            <SimpleGrid component="dl" cols={{ base: 1, sm: 2 }} mt="sm" m={0}>
              {show.map((k) => {
                const label = caseData?.[k]?.label ?? k;
                const value = caseData?.[k]?.value;
                const type = caseData?.[k]?.type;
                const unit = caseData?.[k]?.unit;
                const file = isDocument(value) && files?.versions;
                const late = value == null && caseData?.[k] && schema["x-zm-show-unfilled"]?.includes(k); // issue 483
                return (
                  // a document takes the whole row, so its preview is readable
                  <div key={k} style={file ? { gridColumn: "1 / -1" } : undefined}>
                    <Text component="dt" size="xs" c="dimmed">
                      {label}
                    </Text>
                    <Box component="dd" m={0}>
                      <Text size="sm">{late ? "Not filled yet" : typedText(type ? { "x-zm-type": type, "x-zm-unit": unit } : undefined, value) ?? display(value)}</Text>
                      {file && <FileVersions name={k} label={label} files={files} />}
                    </Box>
                  </div>
                );
              })}
            </SimpleGrid>
          </Paper>
        )}

        {layout.map((section) => section.rows.flat().some((c) => !hidden.has(c.field)) && (
          <Fieldset key={section.key} legend={section.title}>
            <Stack gap="sm">
              {section.rows.map((row, i) => (
                <Grid key={i}>
                  {row.map((cell) => {
                    const field = props[cell.field]; // absent when the field is hidden
                    const note = info[cell.field]; // an `info` field: guidance, no value (S3-55)
                    if (!field && note)
                      return hidden.has(cell.field) ? null : (
                        <Grid.Col key={cell.field} span={{ base: 12, sm: cell.span ?? 12 }}>
                          <Paper withBorder p="sm" role="note" aria-label={note.title}>
                            <Text size="sm" fw={600}>
                              {note.title}
                            </Text>
                            {note.description && <Guidance text={note.description} size="sm" dimmed={false} />}
                          </Paper>
                        </Grid.Col>
                      );
                    return field && !hidden.has(cell.field) ? (
                      <Grid.Col key={cell.field} span={{ base: 12, sm: cell.span ?? 12 }} data-zm-field={cell.field} onBlur={(e: FocusEvent<HTMLDivElement>) => !e.currentTarget.contains(e.relatedTarget) && void leave(cell.field)}>
                        <Field name={cell.field} field={field} form={form} required={!partial && !filled.has(cell.field) && (required.has(cell.field) || needed.has(cell.field))} readOnly={readOnly || field.readOnly === true || filled.has(cell.field) || (partial?.only ? !partial.only.includes(cell.field) : false)} files={files} onUploading={onUploading} loadPeople={loadPeople} typed={field["x-zm-pick-from"] ? regionsTyped(schema, cell.field, form.getValues(), hidden) : undefined} loadPicks={loadPicks} derived={derived} />
                        {warned[cell.field] && (
                          <Text size="xs" mt={4} role="status">
                            {warned[cell.field]}. You can go on: an approver will have to accept it.
                          </Text>
                        )}
                        {typeof field.description === "string" && field.description && !DESCRIBED.has(field["x-zm-type"] ?? "text") && (
                          <Box mt={4}>
                            <Guidance text={field.description} />
                          </Box>
                        )}
                      </Grid.Col>
                    ) : null;
                  })}
                </Grid>
              ))}
            </Stack>
          </Fieldset>
        ))}

        {commentKey && props[commentKey] && !laidOut.has(commentKey) && (
          <Box data-zm-field={commentKey}>
            {/* issue 503: required whatever the decision, as the reason for approving one's own work */}
            <Field name={commentKey} field={props[commentKey]} form={form} required={required.has(commentKey)} readOnly={readOnly} />
            {needsComment.length > 0 && !readOnly && !required.has(commentKey) && (
              <Text size="xs" c="dimmed" mt={4}>
                Required to {needsComment.join(" or ")}
              </Text>
            )}
          </Box>
        )}

        {formLevel.length > 0 && (
          <Alert color="red" title="Couldn't submit">
            {formLevel.join(" · ")}
          </Alert>
        )}

        {!readOnly && (
          <Group>
            {partial || !outcomeKey ? (
              <Button type="submit" loading={pending !== null} disabled={uploading > 0}>
                {submitLabel}
              </Button>
            ) : approval ? (
              <ApprovalBar outcomes={outcomes} choices={approval} pending={pending} disabled={uploading > 0} onDecide={(o, reason) => void submit(o, reason)} />
            ) : (
              outcomes.map((o, i) => o.reasons ? (
                <RejectButton key={o.id} outcome={o} reasons={o.reasons} loading={pending === o.id} disabled={pending !== null || uploading > 0} onReject={(reason) => void submit(o.id, reason)} />
              ) : (
                <Button
                  key={o.id}
                  variant={i === 0 ? "filled" : isReject(o.id) ? "light" : "default"}
                  color={isReject(o.id) ? "red" : undefined}
                  loading={pending === o.id}
                  disabled={pending !== null || uploading > 0}
                  onClick={() => void submit(o.id)}
                >
                  {o.label}
                </Button>
              ))
            )}
          </Group>
        )}
      </Stack>
    </form>
  );
}
