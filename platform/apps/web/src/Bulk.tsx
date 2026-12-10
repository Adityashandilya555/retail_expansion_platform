// `/app/admin/bulk` (issue 248): the client admin picks cases by flow, stage and start-form values (e.g. every Legal
// case in Bengaluru), then holds or resumes them all with a reason each case shows, or sends one of the flow's
// broadcast steps to them. A fixed route of the shell for client admins, loaded only when opened.
import { Button, Group, Select, Stack, Text, Textarea, TextInput, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo, PageHeader } from "@zm/ui";
import { useState } from "react";
import { api, type AppUi } from "./session";

type CaseFilter = components["schemas"]["CaseFilter"];
type Problem = components["schemas"]["Problem"];

const message = (error: Problem | undefined, fallback: string) => error?.errors?.[0]?.message ?? error?.detail ?? fallback;

export function Bulk({ ui }: { ui: AppUi }) {
  const [flowKey, setFlowKey] = useState<string | null>(ui.flows[0]?.key ?? null);
  const [stage, setStage] = useState<string | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [picked, setPicked] = useState<string[] | null>(null);
  const [cast, setCast] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const flow = ui.flows.find((f) => f.key === flowKey);
  const broadcasts = useQuery({
    queryKey: ["app", "admin", "broadcasts"],
    queryFn: async () => (await api.GET("/app/admin/broadcasts")).data ?? [],
  });
  const mine = (broadcasts.data ?? []).filter((b) => b.flow === flowKey && (!stage || b.stages.includes(stage)));
  const filter = (): CaseFilter => ({
    flow: flowKey ?? "",
    stage,
    fields: Object.fromEntries(Object.entries(values).filter(([, v]) => v.trim() !== "").map(([k, v]) => [k, v.trim()])),
  });
  const reset = () => setPicked(null);

  async function preview() {
    setBusy("select");
    const { data, error } = await api.POST("/app/admin/bulk/select", { body: filter() });
    setBusy(null);
    if (!data) return notifyError(message(error, "Couldn't select the cases."));
    setPicked(data.cases);
  }

  async function act(action: "hold" | "resume") {
    setBusy(action);
    const body = { filter: filter(), reason: reason.trim() };
    const { data, error } = await (action === "hold"
      ? api.POST("/app/admin/bulk/hold", { body })
      : api.POST("/app/admin/bulk/resume", { body }));
    setBusy(null);
    if (!data) return notifyError(message(error, "Couldn't do that."));
    const done = action === "hold" ? "put on hold" : "resumed";
    const skipped = data.skipped.length ? ` ${data.skipped.length} skipped (${data.skipped.map((s) => `${s.code}: ${s.why}`).join("; ")}).` : "";
    notifyInfo(`${data.cases.length} cases ${done}`, `It takes a few seconds to apply.${skipped}`);
  }

  async function send() {
    if (!cast) return;
    setBusy("cast");
    const { data, error } = await api.POST("/app/admin/broadcasts/{key}", { params: { path: { key: cast } }, body: filter() });
    setBusy(null);
    if (!data) return notifyError(message(error, "Couldn't send the step."));
    notifyInfo("Sent", data.cases.length ? `The step opened in ${data.cases.join(", ")}.` : "No selected case was in that stage.");
  }

  return (
    <Stack gap="lg">
      <PageHeader title="Bulk actions" description="Act on many cases at once: pick them by stage and start-form values." />
      <Stack gap="sm" maw={560}>
        <Select
          label="Flow"
          data={ui.flows.map((f) => ({ value: f.key, label: f.name }))}
          value={flowKey}
          onChange={(v) => {
            setFlowKey(v);
            setStage(null);
            setValues({});
            reset();
          }}
          allowDeselect={false}
        />
        <Select
          label="Stage (optional)"
          placeholder="Any stage"
          clearable
          data={(flow?.stages ?? []).filter((s) => !s.via).map((s) => ({ value: s.key, label: s.name }))}
          value={stage}
          onChange={(v) => {
            setStage(v);
            reset();
          }}
        />
        {(flow?.start_fields ?? [])
          .filter((f) => ["text", "select", "number", "yes_no"].includes(f.type))
          .map((f) => (
            <TextInput
              key={f.key}
              label={`${f.label} (optional)`}
              value={values[f.key] ?? ""}
              onChange={(e) => {
                const v = e.currentTarget.value;
                setValues((was) => ({ ...was, [f.key]: v }));
                reset();
              }}
            />
          ))}
        <Group>
          <Button variant="default" onClick={() => void preview()} loading={busy === "select"} disabled={!flowKey}>
            Show matching cases
          </Button>
        </Group>
        {picked && (
          <Text size="sm">
            {picked.length === 0
              ? "No case matches."
              : `${picked.length} cases match${stage ? " (those in the stage are acted on)" : ""}: ${picked.join(", ")}`}
          </Text>
        )}
      </Stack>
      <Stack gap="sm" maw={560}>
        <Title order={2} size="h4">
          Hold or resume
        </Title>
        <Textarea label="Why" description="Each case shows it." required value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
        <Group>
          <Button onClick={() => void act("hold")} loading={busy === "hold"} disabled={!flowKey || !reason.trim()}>
            Put on hold
          </Button>
          <Button variant="default" onClick={() => void act("resume")} loading={busy === "resume"} disabled={!flowKey || !reason.trim()}>
            Resume
          </Button>
        </Group>
      </Stack>
      <Stack gap="sm" maw={560}>
        <Title order={2} size="h4">
          Send a step
        </Title>
        {mine.length === 0 ? (
          <Text size="sm" c="dimmed">
            This flow has no step to send{stage ? " in that stage" : ""}.
          </Text>
        ) : (
          <>
            <Select label="Step" data={mine.map((b) => ({ value: b.key, label: b.label }))} value={cast} onChange={setCast} />
            <Group>
              <Button onClick={() => void send()} loading={busy === "cast"} disabled={!cast}>
                Send to the matching cases
              </Button>
            </Group>
          </>
        )}
      </Stack>
    </Stack>
  );
}
