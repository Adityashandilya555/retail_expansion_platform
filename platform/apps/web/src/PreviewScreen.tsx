// Opens one screen of a preview by its name (issue 740): a sample case's page, a flow's start form, or the form of a step
// on a sample case where it is open. Loaded lazily: only previews open it.
import { Loader, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { StartCase } from "@zm/blocks";
import { Notice } from "@zm/ui";
import { Navigate, useParams } from "react-router";
import { api, askPreview, previewAsked, type AppUi } from "./session";

const TRIES = 8; // sets of sample data looked through for a case where the step is open

/** The address of a sample case where the persona has the step open, and the sample data it is in. */
async function stepAddress(step: string): Promise<string | null> {
  const first = previewAsked().seed ?? 0;
  for (let n = 0; n < TRIES; n++) {
    if (n > 0) askPreview({ seed: first + n });
    for (const scope of ["mine", "team"] as const) {
      const { data } = await api.GET("/app/tasks", { params: { query: { scope } } });
      const found = data?.find((t) => t.id.split("~")[0] === step);
      if (found) return `/app/cases/${encodeURIComponent(found.case_code)}?tab=tasks&task=${encodeURIComponent(found.id)}`;
    }
  }
  askPreview({ seed: first });
  return null;
}

async function caseAddress(flow: string): Promise<string | null> {
  const { data } = await api.GET("/app/cases", { params: { query: { flow } } });
  const [row] = data ?? [];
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
  return (
    <Notice tone="warning" title={kind === "step" ? "No sample case has this step open for this role" : "This role sees no sample case of this kind"}>
      <Text size="sm">Pick another persona above, or other sample data, and open the link again.</Text>
    </Notice>
  );
}
