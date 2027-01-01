// Correct a submitted value (S3-61): a menu beside a value in case_fields offers "Correct
// value", which opens a dialog with the field's own input (@zm/forms, one field), a required reason
// and, when the new value reaches a routing rule a finished stage already went by, the API's warning.
import { ActionIcon, Alert, Menu, Modal, Text } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { ZmForm, type FieldError, type FieldSchema } from "@zm/forms";
import { EditIcon, notifyError, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useMemo, useRef, useState } from "react";
import { peopleLoader, useBlocksApi } from "./api";
import type { CaseDetail, FlowOf } from "./cases";

type Field = CaseDetail["sections"][number]["fields"][number];

/** What each workflow field type is as a form property, for a field the start form doesn't have. */
const BY_TYPE: Record<string, FieldSchema> = {
  number: { type: "number", "x-zm-type": "number" },
  currency: { type: "number", "x-zm-type": "currency" },
  percent: { type: "number", "x-zm-type": "percent", "x-zm-validate": { min: 0, max: 100 } },
  yes_no: { type: "boolean", "x-zm-type": "yes_no" },
  date: { type: "string", "x-zm-type": "date" },
  textarea: { type: "string", "x-zm-type": "textarea" },
  select: { type: "string", "x-zm-type": "select" },
  user: { type: "string", "x-zm-type": "user" },
  // S3-55: a multi-select without its options falls back to text below; a percent is checked 0-100
  rating: { type: "integer", minimum: 1, maximum: 5, "x-zm-type": "rating" },
  date_range: { type: "object", properties: { from: { type: "string", format: "date" }, to: { type: "string", format: "date" } }, required: ["from", "to"], "x-zm-type": "date_range" },
  address: { type: "object", properties: { text: { type: "string" } }, required: ["text"], "x-zm-type": "address" },
};

/** The field's schema as its start form has it (options, bounds); a field of a step form is
 * built from its workflow type (a number is a number, not text). */
function propertyOf(flow: FlowOf, field: Field): FieldSchema {
  const properties = (flow?.start_form?.schema as { properties?: Record<string, FieldSchema> } | undefined)?.properties;
  const known = (field.property as FieldSchema | null | undefined) ?? properties?.[field.key] ?? BY_TYPE[field.type ?? ""] ?? { type: "string", "x-zm-type": "text" };
  return { ...known, title: field.label };
}

export function CorrectValue({ code, field, flow }: { code: string; field: Field; flow: FlowOf }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [warning, setWarning] = useState<string | null>(null);
  const [refused, setRefused] = useState<string | undefined>();
  const checked = useRef<string | null>(null); // the value the warning above was asked for
  const path = { code, field: field.key };
  // the dialog's one field is `value`: a person is picked from its own field's list
  const loadPeople = useMemo(() => {
    const load = peopleLoader(api, { case_code: code });
    return () => load(field.key);
  }, [api, code, field.key]);
  const close = () => {
    setOpened(false);
    setWarning(null);
    setRefused(undefined);
    checked.current = null;
  };
  const schema = {
    type: "object" as const,
    properties: {
      value: propertyOf(flow, field),
      reason: { type: "string", title: "Reason", "x-zm-type": "textarea" },
    },
    required: ["value", "reason"],
    additionalProperties: false,
  };
  const layout = [{ key: "correct", title: `Correct ${field.label}`, rows: [[{ field: "value" }], [{ field: "reason" }]] }];

  const send = async (values: Record<string, unknown>): Promise<FieldError[] | undefined> => {
    const { value, reason } = values;
    setRefused(undefined);
    // the first Confirm of a value asks what it touches; a warning waits for a second one
    const asked = JSON.stringify(value);
    if (checked.current !== asked) {
      checked.current = asked;
      const { data, error } = await api.GET("/app/cases/{code}/fields/{field}/correct/preview", { params: { path, query: { value: asked } } });
      if (!data) {
        checked.current = null;
        setRefused(error?.detail ?? "Couldn't check this correction.");
        return error?.errors ?? undefined;
      }
      setWarning(data.warning);
      if (data.warning) return;
    }
    const { data, error } = await api.POST("/app/cases/{code}/fields/{field}/correct", {
      params: { path },
      body: { value: value as never, reason: String(reason ?? "") },
    });
    if (!data) {
      const message = error?.detail ?? "Couldn't correct this value.";
      setRefused(message);
      notifyError(message);
      return error?.errors ?? undefined;
    }
    notifyInfo("Corrected", `${field.label} corrected.`);
    close();
    await Promise.all([queries.invalidateQueries({ queryKey: ["app", "case"] }), queries.invalidateQueries({ queryKey: ["app", "cases"] })]);
  };

  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <ActionIcon variant="subtle" size="sm" aria-label={`Options for ${field.label}`}>
            <EditIcon size={14} aria-hidden />
          </ActionIcon>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Item onClick={() => setOpened(true)}>Correct value</Menu.Item>
        </Menu.Dropdown>
      </Menu>
      <Modal opened={opened} onClose={close} title={`Correct value: ${field.label}`}>
        <Text size="sm" mb="md">
          If you correct this value, someone else may have to approve the step it came from.
        </Text>
        {warning && (
          <Alert color={TONE_COLORS.warning} title="Check before you confirm" mb="md">
            {warning}
          </Alert>
        )}
        {refused && (
          <Text size="sm" c={TONE_COLORS.error} mb="md" role="alert">
            {refused}
          </Text>
        )}
        <ZmForm schema={schema} layout={layout} values={field.value === null || field.value === undefined ? {} : { value: field.value }} submitLabel="Confirm" onSubmit={send} loadPeople={loadPeople} />
      </Modal>
    </>
  );
}
