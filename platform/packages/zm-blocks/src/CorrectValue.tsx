// Correct a submitted value (S3-61): a menu beside a value in case_fields offers "Correct
// value", which opens a dialog with the field's own input (@zm/forms, one field), a required reason
// and, when the new value reaches a routing rule a finished stage already went by, the API's warning.
import { ActionIcon, Alert, Menu, Modal, Text } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { ZmForm, type FieldError, type FieldSchema } from "@zm/forms";
import { EditIcon, notifyError, notifyInfo } from "@zm/ui";
import { useRef, useState } from "react";
import { useBlocksApi } from "./api";
import type { CaseDetail, FlowOf } from "./cases";

type Field = CaseDetail["sections"][number]["fields"][number];

/** The field's schema as its start form has it (options, bounds); a field of another form is plain text. */
function propertyOf(flow: FlowOf, field: Field): FieldSchema {
  const properties = (flow?.start_form?.schema as { properties?: Record<string, FieldSchema> } | undefined)?.properties;
  return { ...(properties?.[field.key] ?? { type: "string", "x-zm-type": "text" }), title: field.label };
}

export function CorrectValue({ code, field, flow }: { code: string; field: Field; flow: FlowOf }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [warning, setWarning] = useState<string | null>(null);
  const [refused, setRefused] = useState<string | undefined>();
  const checked = useRef<string | null>(null); // the value the warning above was asked for
  const path = { code, field: field.key };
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
        {warning && (
          <Alert color="yellow" title="Check before you confirm" mb="md">
            {warning}
          </Alert>
        )}
        {refused && (
          <Text size="sm" c="red" mb="md" role="alert">
            {refused}
          </Text>
        )}
        <ZmForm schema={schema} layout={layout} values={field.value === null || field.value === undefined ? {} : { value: field.value }} submitLabel="Confirm" onSubmit={send} />
      </Modal>
    </>
  );
}
