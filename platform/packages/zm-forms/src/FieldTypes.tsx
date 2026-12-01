// Field types of batch 2 (S2-12): checklist, line items and computed. Each draws a compiled field's value and changes
// it through `onChange`, like the other renderers in ZmForm.
import { ActionIcon, Button, Group, Input, NumberInput, Radio, Stack, Table, Text, TextInput, VisuallyHidden } from "@mantine/core";
import { useId, type ReactNode } from "react";
import { compute, FormulaError } from "./formula";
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

const money = (n: number) => new Intl.NumberFormat("en-IN", { minimumFractionDigits: 0, maximumFractionDigits: 2 }).format(n);

/** Rows of a label and an amount, with their total; rows can be added and removed. Amounts are numbers; a row left
 * without one fails the form's check, so a template row must be filled or removed. */
export function LineItemsField({ value, onChange, label, withAsterisk, error, readOnly }: Common & { value: unknown; onChange: (v: LineItem[]) => void }) {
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
            <Table.Tr key={i}>
              <Table.Td>
                <TextInput aria-label={`Item ${i + 1}`} value={row.label} readOnly={readOnly} onChange={(e) => set(i, { ...row, label: e.currentTarget.value })} />
              </Table.Td>
              <Table.Td>
                <NumberInput
                  aria-label={`Amount ${i + 1}`}
                  value={row.amount ?? ""}
                  readOnly={readOnly}
                  prefix="₹ "
                  thousandSeparator=","
                  thousandsGroupStyle="lakh"
                  onChange={(v) => set(i, { ...row, amount: typeof v === "number" ? v : undefined })}
                />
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
            <Table.Th aria-live="polite">₹ {money(total)}</Table.Th>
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

/** A computed field: its formula's value over the form as it stands (the API computes the stored one the same way). */
export function ComputedField({ field, values, label, withAsterisk, error }: Common & { field: FieldSchema; values: Record<string, unknown> }) {
  const formula = typeof field["x-zm-formula"] === "string" ? field["x-zm-formula"] : null;
  let shown = "";
  if (formula) {
    try {
      const v = compute(formula, values);
      if (v !== null) shown = money(v);
    } catch (e) {
      if (!(e instanceof FormulaError)) throw e; // a release validation let through: nothing to show
    }
  }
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

/** A line items field's starting rows: the case's seed value (task detail's `prefill`), else its template rows. */
export function startingRows(field: FieldSchema): LineItem[] | undefined {
  const rows = field["x-zm-template-rows"];
  return Array.isArray(rows) && rows.length > 0 ? rows.map((label) => ({ label: String(label) })) : undefined;
}
