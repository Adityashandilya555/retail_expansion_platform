import { Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { FileRows } from "@zm/forms";
import { StatusPill } from "@zm/ui";
import { fileApi, useBlocksApi } from "../../src/api";
import { Failed, flowOf, Loading, useCase } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Props = { fields?: string[] };

/** document_checklist v1 (S2-12): the case's document slots, each uploaded (every file its value holds now, issue 733) or
 * still missing, with the files it held before under "Earlier versions". */
export function DocumentChecklist({ props, ui, page }: BlockProps) {
  const api = useBlocksApi();
  const flow = flowOf(ui, page.flow);
  const found = useCase();
  const code = found.data?.code;
  const files = useQuery({
    queryKey: ["app", "case", code, "files"],
    enabled: code !== undefined,
    queryFn: async () => {
      const { data, error, response } = await api.GET("/app/cases/{code}/files", { params: { path: { code: code ?? "" } } });
      if (!data) {
        // a workspace without Storage (D11): every slot is simply empty
        if (response.status === 503 && error?.code === "storage_not_configured") return { off: true as const, rows: [] };
        throw new Error(`GET /app/cases/${code}/files answered ${response.status}`);
      }
      return { off: false as const, rows: data };
    },
  });
  if (!flow) throw new Error("a case page needs a flow");
  // the case first: while it fails the files query never runs, so it would stay pending
  if (found.isError) return <Failed message="Couldn't load the documents." onRetry={() => void found.refetch()} />;
  if (found.isPending || files.isPending) return <Loading />;
  if (files.isError) return <Failed message="Couldn't load the documents." onRetry={() => void files.refetch()} />;

  const wanted = (props as Props).fields;
  const slots = wanted ? wanted.flatMap((k) => flow.document_fields.filter((d) => d.key === k)) : flow.document_fields;
  const held = (field: string) => files.data.rows.filter((f) => f.field === field && f.current);
  const uploaded = (d: (typeof slots)[number]) => held(d.key).length >= (d.min_files ?? 1);
  const { url } = fileApi(api, { case: found.data.code }, found.data.code);

  if (slots.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        This {flow.case_label.toLowerCase()} has no documents to collect.
      </Text>
    );
  }
  const have = slots.filter(uploaded).length;
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {have} of {slots.length} documents uploaded{files.data.off ? " (uploads aren't available in this workspace)" : ""}
      </Text>
      <Stack component="ul" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label="Documents">
        {slots.map((s) => {
          const now = held(s.key);
          const earlier = files.data.rows.filter((f) => f.field === s.key && !f.current);
          const done = uploaded(s);
          return (
            <Stack component="li" key={s.key} gap={4}>
              <Group gap="sm">
                <StatusPill tone={done ? "done" : "queued"}>{done ? "Uploaded" : "Missing"}</StatusPill>
                <Text size="sm" fw={500}>
                  {s.label}
                </Text>
                {(now.length > 1 || (now.length > 0 && !done)) && (
                  <Text size="xs" c="dimmed">
                    {done ? `${now.length} files` : `${now.length} of at least ${s.min_files} files`}
                  </Text>
                )}
              </Group>
              <FileRows label={`${s.label} files`} rows={now} url={url} />
              {earlier.length > 0 && (
                <Text size="xs" c="dimmed">
                  Earlier versions
                </Text>
              )}
              <FileRows label={`${s.label} earlier versions`} rows={earlier} url={url} />
            </Stack>
          );
        })}
      </Stack>
    </Stack>
  );
}
