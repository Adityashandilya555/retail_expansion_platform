import { Button, Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { downloadFile, FileOpens } from "@zm/forms";
import { dayText, notifyError, StatusPill } from "@zm/ui";
import { fileApi, useBlocksApi } from "../../src/api";
import { Failed, flowOf, Loading, useCase } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Props = { fields?: string[] };

/** document_checklist v1 (S2-12): the case's document slots, each uploaded (its latest file) or still missing. */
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
  // newest version first per field (the API's order): the first is the latest
  const latest = (field: string) => files.data.rows.find((f) => f.field === field);

  if (slots.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        This {flow.case_label.toLowerCase()} has no documents to collect.
      </Text>
    );
  }
  const download = async (file: (typeof files.data.rows)[number]) => {
    const ok = await downloadFile(fileApi(api, { case: found.data.code }), file.id, notifyError);
    if (ok && file.opens) await files.refetch(); // who opened it, theirs too
  };
  const have = slots.filter((s) => latest(s.key)).length;
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {have} of {slots.length} documents uploaded{files.data.off ? " (uploads aren't available in this workspace)" : ""}
      </Text>
      <Stack component="ul" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label="Documents">
        {slots.map((s) => {
          const file = latest(s.key);
          return (
            <Group component="li" key={s.key} justify="space-between" wrap="wrap" gap="xs">
              <Group gap="sm">
                <StatusPill tone={file ? "done" : "queued"}>{file ? "Uploaded" : "Missing"}</StatusPill>
                <Text size="sm" fw={500}>
                  {s.label}
                </Text>
              </Group>
              {file && (
                <Group gap="xs">
                  <Text size="xs" c="dimmed">
                    {file.name} · v{file.version}
                    {file.uploaded_by_name ? ` · ${file.uploaded_by_name}` : ""} · {dayText(file.uploaded_at)}
                  </Text>
                  <Button variant="subtle" size="compact-xs" aria-label={`Download ${s.label}`} onClick={() => void download(file)}>
                    Download
                  </Button>
                </Group>
              )}
              {file && <FileOpens name={s.label} opens={file.opens} />}
            </Group>
          );
        })}
      </Stack>
    </Stack>
  );
}
