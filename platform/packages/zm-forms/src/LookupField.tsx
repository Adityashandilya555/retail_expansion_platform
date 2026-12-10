// A lookup field and a select whose options come from a list (S3-56). The picker asks the server as the person types
// (`GET /app/lookups/{form}/{field}?q=`) and shows each record's `show` columns; the API checks the pick at submit and
// copies its fills, so the form sends only `{id}`.
import { MultiSelect, Select, Stack, Text, type SelectProps } from "@mantine/core";
import { useEffect, useState } from "react";

/** One record a lookup may pick: its id (a row id or a case code), its label and its `show` columns. */
export type Pick = { id: string; label: string; columns: Record<string, unknown> };
export type Picks = { items: Pick[]; next_cursor: string | null };
/** A page of what `field` may pick on this form, matching `q`. Keep it stable (useCallback). */
export type LoadPicks = (field: string, q: string, cursor?: string | null) => Promise<Picks>;
/** A lookup's value: the API sets `source` and `label`. */
export type LookupValue = { id: string; label?: string; source?: string };

const isPick = (v: unknown): v is LookupValue => typeof v === "object" && v !== null && typeof (v as LookupValue).id === "string";

const shown = (v: unknown) => (v === null || v === undefined || v === "" ? "—" : typeof v === "boolean" ? (v ? "Yes" : "No") : String(v));

/** Search as the person types: the newest answer wins, a stale one is dropped. */
function usePicks(field: string, load: LoadPicks | undefined, q: string) {
  const [state, setState] = useState<{ q: string; items: Pick[] | null; failed: boolean }>({ q: "", items: null, failed: false });
  useEffect(() => {
    if (!load) return;
    let live = true;
    const timer = setTimeout(() => {
      load(field, q).then(
        (found) => live && setState({ q, items: found.items, failed: false }),
        () => live && setState({ q, items: [], failed: true }),
      );
    }, 200);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [field, load, q]);
  return { ...state, settled: state.items !== null && state.q === q };
}

type Common = Omit<SelectProps, "value" | "onChange" | "data"> & { name: string; load?: LoadPicks; editable: boolean };

/** A lookup: one record, searched on the server; its other `show` columns under each option. */
export function LookupField({ name, load, editable, value, onChange, ...props }: Common & { value: unknown; onChange: (v: LookupValue | null) => void }) {
  const picked = isPick(value) ? value : null;
  const [q, setQ] = useState("");
  const { items, failed, settled } = usePicks(name, editable ? load : undefined, q);
  const found = items ?? [];
  const data = found.map((p) => ({ value: p.id, label: p.label || p.id }));
  // the value it holds always shows, by its label, even when this page of results doesn't have it
  if (picked && !data.some((d) => d.value === picked.id)) data.unshift({ value: picked.id, label: picked.label || picked.id });
  const columns = new Map(found.map((p) => [p.id, p.columns]));
  const renderOption: SelectProps["renderOption"] = ({ option }) => {
    const rest = Object.entries(columns.get(option.value) ?? {}).slice(1);
    return (
      <Stack gap={0}>
        <Text size="sm">{option.label}</Text>
        {rest.length > 0 && (
          <Text size="xs" c="dimmed">
            {rest.map(([, v]) => shown(v)).join(" · ")}
          </Text>
        )}
      </Stack>
    );
  };
  return (
    <Select
      {...props}
      searchable
      clearable={editable}
      filter={({ options }) => options} // the server has searched
      data={data}
      value={picked?.id ?? null}
      searchValue={editable ? undefined : (picked?.label ?? "")}
      onSearchChange={(s) => {
        if (s !== (picked?.label ?? "")) setQ(s);
      }}
      onChange={(id) => {
        const pick = found.find((p) => p.id === id);
        onChange(id ? { id, label: pick?.label ?? picked?.label } : null);
      }}
      renderOption={renderOption}
      description={editable && !load ? "Can't search here" : props.description}
      nothingFoundMessage={!settled ? "Searching…" : failed ? "Couldn't search. Try again." : "Nothing matches"}
    />
  );
}

/** A select or multi-select whose options are a list's active rows (`x-zm-options-from`): what it stores is the
 * option's text, as a fixed option's id. */
export function ListSelectField({ name, load, editable, multiple, value, onChange, ...props }: Common & { multiple: boolean; value: unknown; onChange: (v: string | string[] | null) => void }) {
  const { items, failed } = usePicks(name, editable ? load : undefined, "");
  const options = new Set((items ?? []).map((p) => p.id));
  // a stored value no longer offered (its row deactivated) still shows
  const held = (Array.isArray(value) ? value : value ? [value] : []).map(String);
  for (const h of held) options.add(h);
  const data = [...options];
  const description = editable && !load ? "Can't load the options here" : failed ? "Couldn't load the options" : props.description;
  if (multiple) {
    return <MultiSelect {...(props as object)} searchable clearable={editable} data={data} value={held} onChange={onChange} description={description} />;
  }
  return <Select {...props} searchable clearable={editable} data={data} value={held[0] ?? null} onChange={onChange} description={description} />;
}
