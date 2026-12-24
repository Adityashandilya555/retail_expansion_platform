// Field types of batch 2 (S2-12): checklist, line items and computed. Each draws a compiled field's value and changes
// it through `onChange`, like the other renderers in ZmForm.
import { ActionIcon, Button, Group, Input, Radio, Stack, Table, Text, TextInput, VisuallyHidden } from "@mantine/core";
import { useId, type ReactNode } from "react";
import { CurrencyInput } from "./CurrencyInput";
import { numberFormat } from "@zm/ui";
import { currencyText, unitText } from "./format";
import type { FieldSchema } from "./validate";

type Common = { label: string; withAsterisk: boolean; error?: ReactNode; readOnly: boolean };

const CHOICES = [
  { value: "yes", label: "Yes" },
  { value: "no", label: "No" },
  { value: "na", label: "N/A" },
] as const;

/** One Yes / No / N/A answer per item; the value is `{item id: "yes" | "no" | "na"}`. */
export function ChecklistField({ field, value, onChange, label, withAsterisk, error, readOnly }: Common & { field: FieldSchema; value: unknown; onChange: (v: Record<string, string>) => void }) {
  const id = useId();
  const answers = value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, string>) : {};
  const items = field["x-zm-options"] ?? [];
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-label`} labelElement="div">
      <Stack gap="xs" mt={4} role="group" aria-labelledby={`${id}-label-label`}>
        {items.map((item) => (
          <Radio.Group
            key={item.id}
            label={item.label}
            value={answers[item.id] ?? null}
            onChange={(v) => onChange({ ...answers, [item.id]: v })}
            readOnly={readOnly}
          >
            <Group mt={2} gap="md">
              {CHOICES.map((c) => (
                <Radio key={c.value} value={c.value} label={c.label} disabled={readOnly} />
              ))}
            </Group>
          </Radio.Group>
        ))}
      </Stack>
    </Input.Wrapper>
  );
}

export type LineItem = { label: string; amount?: number };

// a computed value in the client's digit grouping, without a currency: it need not be money
const money = (n: number) => numberFormat({ minimumFractionDigits: 0, maximumFractionDigits: 2 }).format(n);

/** Rows of a label and an amount, with their total; rows can be added and removed. Amounts are numbers (typed as 3 L
 * too, issue 338); a row left without one fails the form's check, so a template row must be filled or removed.
 * `cellErrors`: a row's own errors by `<row>/<label or amount>`, each shown at its box (issue 479). */
export function LineItemsField({ value, onChange, label, withAsterisk, error, cellErrors = {}, readOnly }: Common & { value: unknown; onChange: (v: LineItem[]) => void; cellErrors?: Record<string, ReactNode> }) {
  const id = useId();
  const rows: LineItem[] = Array.isArray(value) ? (value as LineItem[]) : [];
  const set = (i: number, row: LineItem) => onChange(rows.map((r, j) => (j === i ? row : r)));
  const total = rows.reduce((sum, r) => sum + (typeof r.amount === "number" ? r.amount : 0), 0);
  return (
    <Input.Wrapper label={label} withAsterisk={withAsterisk} error={error} id={`${id}-wrap`} labelElement="div">
      <Table mt={4} withRowBorders={false} aria-labelledby={`${id}-wrap-label`}>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>Item</Table.Th>
            <Table.Th>Amount</Table.Th>
            {!readOnly && (
              <Table.Th>
                <VisuallyHidden>Remove</VisuallyHidden>
              </Table.Th>
            )}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((row, i) => (
            <Table.Tr key={i} style={{ verticalAlign: "top" }}>
              <Table.Td>
                <TextInput aria-label={`Item ${i + 1}`} data-zm-cell={`${i}/label`} error={cellErrors[`${i}/label`]} value={row.label} readOnly={readOnly} onChange={(e) => set(i, { ...row, label: e.currentTarget.value })} />
              </Table.Td>
              <Table.Td>
                {/* takes 25 L / 2.5 cr like a currency field, with the amount in words (issue 338) */}
                <CurrencyInput aria-label={`Amount ${i + 1}`} data-zm-cell={`${i}/amount`} error={cellErrors[`${i}/amount`]} value={row.amount ?? ""} readOnly={readOnly} onChange={(v) => set(i, { ...row, amount: typeof v === "number" ? v : undefined })} />
              </Table.Td>
              {!readOnly && (
                <Table.Td>
                  <ActionIcon variant="subtle" color="gray" aria-label={`Remove item ${i + 1}`} onClick={() => onChange(rows.filter((_, j) => j !== i))}>
                    ×
                  </ActionIcon>
                </Table.Td>
              )}
            </Table.Tr>
          ))}
        </Table.Tbody>
        <Table.Tfoot>
          <Table.Tr>
            <Table.Th>Total</Table.Th>
            <Table.Th aria-live="polite">{currencyText(total)}</Table.Th>
            {!readOnly && <Table.Td />}
          </Table.Tr>
        </Table.Tfoot>
      </Table>
      {!readOnly && (
        <Button variant="subtle" size="xs" onClick={() => onChange([...rows, { label: "" }])}>
          Add item
        </Button>
      )}
    </Input.Wrapper>
  );
}

/** A computed field: its value over the form as it stands (`withComputed`, after any computed field it reads; the API
 * computes the stored one the same way). */
export function ComputedField({ value, label, withAsterisk, error, unit }: Common & { value: unknown; unit?: string }) {
  const shown = typeof value === "number" ? (unit ? unitText(value, unit) : money(value)) : ""; // "3 years" (issue 339)
  return (
    <TextInput
      label={label}
      withAsterisk={withAsterisk}
      error={error}
      readOnly
      variant="filled"
      value={shown}
      placeholder="Worked out once its inputs are filled"
      description={
        <Text component="span" size="xs" c="dimmed">
          Worked out from the form
        </Text>
      }
    />
  );
}

/** Drops the rows of an optional line items field that are still its untouched template rows (a label from the
 * template, no amount), so leaving the field alone doesn't fail the form; nothing left drops the field. A template
 * row left blank beside rows the user filled is dropped too: an optional list keeps only what was answered. */
export function untouchedRowsDropped(field: FieldSchema, rows: unknown): LineItem[] | undefined {
  if (!Array.isArray(rows)) return undefined;
  const template = new Set((startingRows(field) ?? []).map((r) => r.label));
  const kept = (rows as LineItem[]).filter((r) => typeof r.amount === "number" || !template.has(r.label));
  return kept.length > 0 ? kept : undefined;
}

/** A line items field's starting rows: the case's seed value (task detail's `prefill`), else its template rows. */
export function startingRows(field: FieldSchema): LineItem[] | undefined {
  const rows = field["x-zm-template-rows"];
  return Array.isArray(rows) && rows.length > 0 ? rows.map((label) => ({ label: String(label) })) : undefined;
}
