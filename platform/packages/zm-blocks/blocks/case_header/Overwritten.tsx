// On the case's page: the answers replaced for another that this user may accept or correct (issue 644).
import { Stack, Text } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { Notice, notifyError, notifyInfo } from "@zm/ui";
import { useBlocksApi } from "../../src/api";
import { flowOf, type CaseDetail } from "../../src/cases";
import { CorrectValue } from "../../src/CorrectValue";
import type { BlockProps } from "../../src/registry";
import { Replaced, type Overwrite } from "../../src/Replaced";

export function Overwritten({ c, ui }: { c: CaseDetail; ui: BlockProps["ui"] }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const fields = c.sections.flatMap((s) => s.fields);
  const accept = async ({ id, label, seen }: Overwrite) => {
    try {
      const { error, response } = await api.POST("/app/cases/{code}/overwrites/{review}/accept", { params: { path: { code: c.code, review: id } }, body: { seen } });
      if (response.ok) notifyInfo("Accepted", `${label} stays as it is.`);
      else notifyError(error?.detail ?? "Couldn't accept it.");
      await queries.invalidateQueries({ queryKey: ["app"] });
    } catch {
      notifyError("Couldn't accept it."); // the network
    }
  };
  return (
    <Notice tone="warning" title="One answer replaced another">
      <Stack gap="md">
        <Text size="sm">Two people answered this at the same time, and a rule reads it. Accept the answer, or correct it.</Text>
        {c.overwrites.map((o) => {
          const field = fields.find((f) => f.key === o.field && f.can_correct);
          return (
            <Stack key={o.id} gap={2}>
              <Text size="sm" fw={600}>
                {o.label}
              </Text>
              <Replaced o={o} accept={() => accept(o)} more={field && <CorrectValue code={c.code} field={field} flow={flowOf(ui, c.flow)} />} />
            </Stack>
          );
        })}
      </Stack>
    </Notice>
  );
}
