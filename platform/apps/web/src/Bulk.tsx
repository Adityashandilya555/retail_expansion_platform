// `/app/admin/bulk` (issue 248): the client admin picks cases by flow, stage and start-form values (e.g. every Legal
// case in Bengaluru), sees them, and holds or resumes the ticked ones with a reason each case shows, or sends one of the
// flow's broadcast steps to them. Nothing can be done before the cases are shown, and the API gets their codes, never
// the filter (issue 698). A fixed route of the shell for client admins, loaded only when opened.
import { Box, Button, Fieldset, Group, Modal, Paper, Select, Stack, Text, Textarea, TextInput, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, PageHeader, type Column } from "@zm/ui";
import { useEffect, useMemo, useRef, useState } from "react";
import { api, type AppUi } from "./session";

type CaseFilter = components["schemas"]["CaseFilter"];
type Found = components["schemas"]["SelectedOut"];
type Problem = components["schemas"]["Problem"];
type Act = "hold" | "resume" | "send";
/** What was listed, and the filter it was listed by: the controls may say something else by now. `from`: how many came
 * in the batches before. */
type Shown = Found & { filter: CaseFilter; from: number };
/** The named cases of one action; `resume` of a result's cases asks for its own reason. */
type Job = { act: Act; flow: string; stage: string | null; codes: string[] };
type Result = { job: Job; done: string[]; skipped: components["schemas"]["Skipped"][] };

const BATCH = 500; // what the API lists, and takes, at once
const MANY = 50; // more than this is asked about first

const message = (error: Problem | undefined, fallback: string) => error?.errors?.[0]?.message ?? error?.detail ?? fallback;
const YES_NO = [
  { value: "true", label: "Yes" },
  { value: "false", label: "No" },
];
const COLUMNS: Column<Found["cases"][number]>[] = [
  { key: "code", header: "Code", sortValue: (c) => c.code },
  { key: "title", header: "Name", sortValue: (c) => c.title },
  { key: "stages", header: "Stage", render: (c) => c.stages.join(", ") || "—", sortValue: (c) => c.stages.join(", ") },
];

/** Before an action on many: how many it is, with that number to type; and the reason, for one that has none yet. */
function Confirm({ title, says, count, why, open, onClose, onYes }: { title: string; says?: string; count?: number; why: boolean; open: boolean; onClose: () => void; onYes: (reason: string) => void }) {
  const [typed, setTyped] = useState("");
  const [reason, setReason] = useState("");
  // off while the dialog fades: a double-click acts once
  const ready = open && (count === undefined || typed.trim() === String(count)) && (!why || reason.trim() !== "");
  return (
    <Stack gap="sm">
      {says && <Text size="sm">{says}</Text>}
      {why && <Textarea label="Why" description="Each one shows it." required maxLength={1000} value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />}
      {count !== undefined && <TextInput label={`Type ${count} to confirm`} required inputMode="numeric" autoComplete="off" value={typed} onChange={(e) => setTyped(e.currentTarget.value)} />}
      <Group justify="flex-end">
        <Button variant="default" onClick={onClose}>
          Cancel
        </Button>
        <Button disabled={!ready} onClick={() => onYes(reason.trim())}>
          {title}
        </Button>
      </Group>
    </Stack>
  );
}

export function Bulk({ ui }: { ui: AppUi }) {
  const [flowKey, setFlowKey] = useState<string | null>(ui.flows[0]?.key ?? null);
  const [stage, setStage] = useState<string | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [shown, setShown] = useState<Shown | null>(null);
  const [ticked, setTicked] = useState<string[]>([]);
  const [cast, setCast] = useState<string | null>(null);
  const [asking, setAsking] = useState<Job | null>(null);
  const [open, setOpen] = useState(false); // its dialog: closed, it still says what it said while it fades
  const [busy, setBusy] = useState<Act | "select" | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const running = useRef(false); // a second click can come before the buttons are drawn off
  const resultRef = useRef<HTMLDivElement>(null);
  useEffect(() => resultRef.current?.focus(), [result]); // its button is off by now: the keyboard goes on from here
  const flow = ui.flows.find((f) => f.key === flowKey);
  const broadcasts = useQuery({
    queryKey: ["app", "admin", "broadcasts"],
    queryFn: async () => (await api.GET("/app/admin/broadcasts")).data ?? [],
  });
  const fields = (flow?.start_fields ?? []).filter((f) => ["text", "select", "number", "yes_no"].includes(f.type));
  // a choice without options of its own picks from a data list
  const lists = useQuery({
    queryKey: ["app", "admin", "bulk", "options", flowKey],
    queryFn: async () => {
      const { data } = await api.GET("/app/admin/bulk/options/{flow}", { params: { path: { flow: flowKey ?? "" } } });
      if (!data) throw new Error("Request failed");
      return data;
    },
    enabled: fields.some((f) => f.type === "select" && !f.options),
  });
  const mine = (broadcasts.data ?? []).filter((b) => b.flow === flowKey && (!stage || b.stages.includes(stage)));
  const step = mine.find((b) => b.key === cast);

  const nounsOf = (key: string | null) => {
    const f = ui.flows.find((x) => x.key === key);
    return { one: f?.case_label.toLowerCase() ?? "case", many: f?.case_label_plural.toLowerCase() ?? "cases" };
  };
  const some = (n: number, key = flowKey) => `${n} ${n === 1 ? nounsOf(key).one : nounsOf(key).many}`;
  const { one, many } = nounsOf(flowKey);

  const reset = () => {
    setShown(null);
    setTicked([]);
  };
  const filterBy = (key: string, value: string) => {
    setValues((was) => ({ ...was, [key]: value }));
    reset();
  };

  /** The answer, or undefined once the person was told what went wrong. */
  async function call<T>(what: Act | "select", request: Promise<{ data?: T; error?: Problem }>, fallback: string): Promise<T | undefined> {
    setBusy(what);
    try {
      const { data, error } = await request;
      if (!data) notifyError(message(error, fallback));
      return data;
    } catch {
      notifyError(fallback);
    } finally {
      setBusy(null);
    }
  }

  async function show(after?: Shown) {
    const filter = after?.filter ?? {
      flow: flowKey ?? "",
      stage,
      fields: Object.fromEntries(Object.entries(values).flatMap(([k, v]) => (v.trim() ? [[k, v.trim()]] : []))),
    };
    const last = after?.cases.at(-1)?.code;
    const found = await call("select", api.POST("/app/admin/bulk/select", { body: last ? { ...filter, after: last } : filter }), `Couldn't list the ${many}.`);
    if (!found) return;
    setShown({ ...found, filter, from: after ? after.from + after.cases.length : 0 });
    setTicked(found.cases.map((c) => c.code));
  }

  async function run({ act, ...to }: Job, why: string) {
    if (running.current) return;
    running.current = true;
    const failed = "Couldn't do that.";
    const data = await (act === "send"
      ? call(act, api.POST("/app/admin/broadcasts/{key}", { params: { path: { key: cast ?? "" } }, body: to }), "Couldn't send the step.")
      : call(act, act === "hold" ? api.POST("/app/admin/bulk/hold", { body: { ...to, reason: why } }) : api.POST("/app/admin/bulk/resume", { body: { ...to, reason: why } }), failed));
    running.current = false;
    if (!data) return;
    setResult({ job: { act, ...to }, done: data.cases, skipped: data.skipped ?? [] });
    setTicked([]);
    if (act !== "send") setReason("");
  }

  // up to 500 rows: not drawn again for each letter of the reason
  const table = useMemo(
    () => shown && <DataTable caption={`Matching ${many}`} columns={COLUMNS} rows={shown.cases} rowKey={(c) => c.code} selection={{ selected: ticked, onChange: setTicked }} />,
    [shown, ticked, many],
  );

  const filtered = !!shown && (!!shown.filter.stage || Object.keys(shown.filter.fields ?? {}).length > 0);
  const ask = (job: Job) => {
    setAsking(job);
    setOpen(true);
  };
  /** Without a filter, or for many, the number is asked first. */
  const start = (act: Act) => {
    if (!shown) return;
    const job = { act, flow: shown.filter.flow, stage: shown.filter.stage ?? null, codes: ticked };
    if (filtered && ticked.length <= MANY) void run(job, reason.trim());
    else ask(job);
  };
  const label = ({ act, codes, flow: key }: Pick<Job, "act" | "codes" | "flow">) =>
    act === "hold" ? `Put ${some(codes.length, key)} on hold` : act === "resume" ? `Resume ${some(codes.length, key)}` : `Send to ${some(codes.length, key)}`;
  const button = (act: Act) => label({ act, codes: ticked, flow: flowKey ?? "" });
  const again = asking !== null && asking.codes === result?.done; // "Resume these", not the ticked ones
  const says = () => {
    if (!asking || !shown || again) return undefined;
    const n = asking.codes.length;
    if (filtered) return n === shown.total ? `This is every ${one} that matches: ${n}.` : `This is ${n} of the ${some(shown.total)} that match.`;
    return n === shown.total ? `This is every open ${one} of ${flow?.name}: ${n}.` : `This is ${n} of the ${shown.total} open ${many} of ${flow?.name}.`;
  };
  const DID: Record<Act, (n: string) => string> = { hold: (n) => `${n} put on hold`, resume: (n) => `${n} resumed`, send: (n) => `The step opened in ${n}` };

  return (
    <Stack gap="lg">
      <PageHeader title="Bulk actions" description={`Act on many ${many} at once: pick them by stage and start-form values, then tick the ones you mean.`} />
      {result && (
        <Paper withBorder p="md" ref={resultRef} tabIndex={-1} component="section" aria-label="Result">
          <Stack gap="xs">
            <Title order={2} size="h4">
              {DID[result.job.act](some(result.done.length, result.job.flow))}
            </Title>
            {result.job.act === "hold" && result.done.length > 0 && (
              <Group>
                <Button variant="default" loading={busy === "resume"} disabled={!!busy} onClick={() => ask({ act: "resume", flow: result.job.flow, stage: null, codes: result.done })}>
                  {result.done.length === 1 ? "Resume this one" : `Resume these ${result.done.length}`}
                </Button>
              </Group>
            )}
            <Text size="sm">{result.skipped.length > 0 ? `${result.skipped.length} skipped:` : "Nothing skipped."}</Text>
            {/* hundreds of codes don't push the rest of the page away */}
            <Box mah={200} style={{ overflowY: "auto" }} role="group" aria-label="Codes" tabIndex={0}>
              {result.skipped.length > 0 && (
                <Box component="ul" m={0} mb="xs" pl="lg">
                  {result.skipped.map((s) => (
                    <Text key={s.code} component="li" size="sm">{`${s.code}: ${s.why}`}</Text>
                  ))}
                </Box>
              )}
              {result.done.length > 0 && <Text size="sm">{`Done: ${result.done.join(", ")}`}</Text>}
            </Box>
          </Stack>
        </Paper>
      )}
      <Fieldset variant="unstyled" disabled={!!busy}>
        <Stack gap="lg">
          <Stack gap="sm" maw={560}>
            <Select
              label="Flow"
              data={ui.flows.map((f) => ({ value: f.key, label: f.name }))}
              value={flowKey}
              onChange={(v) => {
                setFlowKey(v);
                setStage(null);
                setValues({});
                setCast(null);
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
            {fields.map((f) => {
              const name = `${f.label} (optional)`;
              const value = values[f.key] ?? "";
              return f.type === "yes_no" || (f.type === "select" && (f.options || !lists.isError)) ? (
                <Select
                  key={f.key}
                  label={name}
                  placeholder="Any"
                  clearable
                  searchable={f.type === "select"}
                  limit={100}
                  data={f.type === "yes_no" ? YES_NO : (f.options?.map((o) => ({ value: o.id, label: o.label })) ?? lists.data?.[f.key] ?? [])}
                  value={value || null}
                  onChange={(v) => filterBy(f.key, v ?? "")}
                />
              ) : (
                <TextInput key={f.key} label={name} value={value} onChange={(e) => filterBy(f.key, e.currentTarget.value)} />
              );
            })}
            <Group>
              <Button variant="default" onClick={() => void show()} loading={busy === "select"} disabled={!flowKey}>
                {`Show matching ${many}`}
              </Button>
            </Group>
          </Stack>
          {shown && (
            <Stack gap="sm">
              <Text size="sm" role="status">
                {shown.total === 0 ? `No open ${one} matches.` : `${some(shown.total)} ${shown.total === 1 ? "matches" : "match"}.`}
                {shown.total > BATCH && ` Act on them in batches of ${BATCH}: these are ${shown.from + 1} to ${shown.from + shown.cases.length}.`}
              </Text>
              {shown.cases.length > 0 && (
                <Box mah={420} style={{ overflowY: "auto" }}>
                  {table}
                </Box>
              )}
              {shown.more && (
                <Group>
                  <Button variant="default" onClick={() => void show(shown)}>
                    Show the next batch
                  </Button>
                </Group>
              )}
            </Stack>
          )}
          {shown && shown.cases.length > 0 && (
            <>
              <Stack gap="sm" maw={560}>
                <Title order={2} size="h4">
                  Hold or resume
                </Title>
                <Textarea label="Why" description={`Each ${one} shows it.`} required maxLength={1000} value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
                <Group>
                  <Button onClick={() => start("hold")} loading={busy === "hold"} disabled={!ticked.length || !reason.trim()}>
                    {button("hold")}
                  </Button>
                  <Button variant="default" onClick={() => start("resume")} loading={busy === "resume"} disabled={!ticked.length || !reason.trim()}>
                    {button("resume")}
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
                    <Select label="Step" data={mine.map((b) => ({ value: b.key, label: b.label }))} value={step?.key ?? null} onChange={setCast} />
                    <Group>
                      <Button onClick={() => start("send")} loading={busy === "send"} disabled={!step || !ticked.length}>
                        {button("send")}
                      </Button>
                    </Group>
                  </>
                )}
              </Stack>
            </>
          )}
        </Stack>
      </Fieldset>
      {/* always there, so that closing it gives the keyboard back to the button that opened it */}
      <Modal opened={open} onClose={() => setOpen(false)} title={asking && label(asking)} closeButtonProps={{ "aria-label": "Close" }}>
        {asking && (
          <Confirm
            title={label(asking)}
            says={says()}
            count={again && asking.codes.length <= MANY ? undefined : asking.codes.length}
            why={again}
            open={open}
            onClose={() => setOpen(false)}
            onYes={(why) => {
              setOpen(false);
              void run(asking, again ? why : reason.trim());
            }}
          />
        )}
      </Modal>
    </Stack>
  );
}
