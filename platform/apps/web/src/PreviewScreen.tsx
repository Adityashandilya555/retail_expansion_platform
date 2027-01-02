// Opens one screen of a preview by its name (issue 740): a sample case's page, a flow's start form, or the form of a step
// on a sample case where it is open. Loaded lazily: only previews open it.
import { Loader, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { StartCase } from "@zm/blocks";
import { Notice } from "@zm/ui";
import { Navigate, useParams } from "react-router";
import { PREVIEW_POLL_MS } from "./livePreview";
import { api, askPreview, type AppUi } from "./session";

/** The address of a sample case where the persona has the step open. The sample data gets one more case, which has it open
 * (`X-Preview-Step`): the others are at points of their own. */
async function stepAddress(step: string): Promise<string | null> {
  askPreview({ step });
  for (const scope of ["mine", "team"] as const) {
    const { data, error, response } = await api.GET("/app/tasks", { params: { query: { scope } } });
    if (!data && response.status !== 403) throw new Error(error?.detail ?? "The preview can't be read."); // 403: a level without a team
    const found = data?.find((t) => t.id.split("~")[0] === step);
    if (found) return `/app/cases/${encodeURIComponent(found.case_code)}?tab=tasks&task=${encodeURIComponent(found.id)}`;
  }
  return null;
}

async function caseAddress(flow: string): Promise<string | null> {
  const { data, error } = await api.GET("/app/cases", { params: { query: { flow } } });
  if (!data) throw new Error(error?.detail ?? "The preview can't be read.");
  const [row] = data;
  return row ? `/app/cases/${encodeURIComponent(row.code)}` : null;
}

export default function PreviewScreen({ ui }: { ui: AppUi }) {
  const { kind = "", key = "" } = useParams();
  const flow = ui.flows.find((f) => f.key === key);
  const at = useQuery({
    queryKey: ["preview", "screen", kind, key],
    queryFn: () => (kind === "step" ? stepAddress(key) : caseAddress(key)),
    enabled: kind !== "start",
    staleTime: Infinity,
    retry: false,
    refetchInterval: (q) => (q.state.status === "error" ? PREVIEW_POLL_MS : false), // the draft can't be drawn just now: an undo brings it back
  });
  if (kind === "start") {
    if (!flow?.start_form) return <Notice tone="warning" title="This role can't start one, so it doesn't see this form. Pick another persona above." />;
    return (
      <Stack align="flex-start">
        <Title order={2}>{`New ${flow.case_label}`}</Title>
        <StartCase flow={flow} openAtFirst />
      </Stack>
    );
  }
  if (at.isPending) return <Loader aria-label="Finding a sample to open" />;
  if (at.data) return <Navigate to={at.data} replace />;
  if (at.isError) return <Notice tone="warning" title={`It opens here once the draft can be drawn: ${at.error.message}`} />;
  return (
    <Notice tone="warning" title={kind === "step" ? "This role doesn't do this step" : "This role sees no sample case of this kind"}>
      <Text size="sm">{`Pick another persona above${kind === "step" ? "" : ", or other sample data,"} and open the link again.`}</Text>
    </Notice>
  );
}
