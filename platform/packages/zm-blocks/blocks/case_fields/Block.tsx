import { Group, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { lazy, Suspense } from "react";
import { FieldValue, flowOf, WithCase } from "../../src/cases";
import { FieldHistory } from "../../src/FieldHistory";
import type { BlockProps } from "../../src/registry";
import type { FieldSchema } from "@zm/forms";

const CorrectValue = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.CorrectValue }))); // who may correct it alone

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { sections?: string[] };

/** The name in `sections` for what the steps filled in: the API sends each step as the section `step.<task id>`. */
const STEPS = "_steps";

/** case_fields v1 (S1-25, #92): the start-form values, then what each step filled in (issue 476), read-only, as the
 * API masked them by level. A field added after the case's release reads "—" with the release that added it (S2-25). */
export function CaseFields({ props, ui, page }: BlockProps) {
  const { sections } = props as Props;
  const flow = flowOf(ui, page.flow);
  return (
    <WithCase ui={ui} page={page}>
      {(c) => {
        // a value on no form shows to a user who is no client admin only where `sections` names Other details
        const mine = sections?.includes("_other") ? c.sections : c.sections.map((s) => ({ ...s, fields: s.fields.filter((f) => !f.named_only) }));
        const shown = mine.filter((s) => s.fields.length > 0 && (!sections || sections.includes(s.key.startsWith("step.") ? STEPS : s.key)));
        if (shown.length === 0)
          return (
            <Text size="sm" c="dimmed">
              No details yet
            </Text>
          );
        return (
          <Stack gap="lg">
            {shown.map((s) => (
              <Stack key={s.key} gap="xs" component="section" aria-label={s.title}>
                <Title order={2} size="h5">
                  {s.title}
                </Title>
                <SimpleGrid component="dl" cols={{ base: 1, sm: 2 }} spacing="sm" m={0}>
                  {s.fields.map((f) => (
                    <div key={f.key}>
                      <Text component="dt" size="sm" c="dimmed">
                        {f.label}
                      </Text>
                      <Group component="dd" gap={4} m={0} wrap="nowrap">
                        <Text span>
                          <FieldValue flow={flow} field={f.key} value={f.value} property={f.property as FieldSchema | null | undefined} type={f.type} unit={f.unit} caseCode={c.code} />
                          {f.since !== null && (
                            <Text span size="xs" c="dimmed">
                              {` added in v${f.since}`}
                            </Text>
                          )}
                        </Text>
                        <FieldHistory code={c.code} field={f.key} label={f.label} flow={flow} property={f.property as FieldSchema | null | undefined} type={f.type} />
                        {f.can_correct && (
                          <Suspense fallback={null}>
                            <CorrectValue code={c.code} field={f} flow={flow} />
                          </Suspense>
                        )}
                      </Group>
                    </div>
                  ))}
                </SimpleGrid>
              </Stack>
            ))}
          </Stack>
        );
      }}
    </WithCase>
  );
}
