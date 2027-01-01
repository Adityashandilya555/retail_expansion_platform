// Approvals a newer release added to a step a case had already done (issue 844). The case is asked for just that one: its
// page says what is missing and what waits for it, the approver's form says what it covers, whoever works before a stage
// that waits hears it before they send, and the next team sees the step it can't open yet, with whom it waits for.
import { Alert, Group, Paper, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { dayText, Notice, timeText } from "@zm/ui";
import { Lock } from "lucide-react";
import { useId, type ReactNode } from "react";
import { useBlocksApi } from "./api";
import { CaseCode, Failed, FieldValue, Loading } from "./cases";
import type { AppUi } from "./registry";

type Approval = components["schemas"]["CaseApprovalOut"];

const HELD = ["to_choose", "open", "refused", "paused"];
const held = (a: Approval) => HELD.includes(a.status);
const list = (words: string[]) => words.join(" and ");

/** Who has it now: "Asked: Legal · L3, since 30 Dec". */
function whoHas(a: Approval): string {
  if (a.status === "refused") return `Refused by ${a.by_name ?? "the approver"}${a.text ? `: “${a.text}”` : ""}. A client admin says what happens next.`;
  if (a.status === "open") return `Asked: ${a.asked.join(", ")}, since ${dayText(a.since)}.`;
  if (a.status === "paused") return "Its step is being done again, and is approved then.";
  return "A client admin has to say who decides.";
}

function useApprovals(code: string) {
  const api = useBlocksApi();
  return useQuery({
    queryKey: ["app", "case", code, "missing-approvals"],
    queryFn: async () => (await api.GET("/app/cases/{code}/missing-approvals", { params: { path: { code } } })).data ?? [],
  });
}

/** On the case's page: what it still lacks, who has it and what waits for it; and what was waived. */
export function CaseApprovals({ code, label }: { code: string; label: string }) {
  const found = useApprovals(code).data ?? [];
  const noun = label.toLowerCase();
  return (
    <>
      {found.map((a) => {
        if (!held(a))
          return (
            <Text key={a.id} size="sm" c="dimmed" style={{ overflowWrap: "anywhere" }}>
              {/* nobody waived it when the release itself asks for it only from now on */}
              {a.name}: {a.by_name ? `waived by ${a.by_name}` : "not asked for here"}. {a.text}
            </Text>
          );
        const stages = a.waits_before.map((w) => w.name);
        const now = a.waiting.filter((w) => w !== "Finish");
        const title = now.length > 0 ? `${list(now)} waits for an approval` : a.waiting.length > 0 ? `This ${noun} can't finish yet` : "An approval is missing";
        return (
          <Notice key={a.id} tone="warning" title={title}>
            <Text size="sm" fw={600}>
              {a.name}
            </Text>
            <Text size="sm" style={{ overflowWrap: "anywhere" }}>
              {whoHas(a)}
            </Text>
            {a.waiting.length === 0 && <Text size="sm">{stages.length > 0 ? `${list(stages)} can't start without it.` : `The ${noun} goes on, and can't finish without it.`}</Text>}
          </Notice>
        );
      })}
    </>
  );
}

/** Above the form of a step that leads to a stage that will wait: sending is fine, the case waits, not the person. */
export function WaitsAfter({ code, stage }: { code: string; stage: string | null }) {
  const found = (useApprovals(code).data ?? []).filter(held);
  const next = found.flatMap((a) => a.waits_before.filter((w) => stage !== null && w.after.includes(stage)).map((w) => ({ a, w })));
  if (next.length === 0) return null;
  return (
    <Stack gap="xs">
      {next.map(({ a, w }) => (
        <Alert key={`${a.id}:${w.stage}`} variant="light" title={`${w.name} waits for an approval`}>
          <Text size="sm">
            It needs {a.name}. {whoHas(a)} You can send your step.
          </Text>
        </Alert>
      ))}
    </Stack>
  );
}

/** Around the approver's form (`children`): why they are asked now, and each time the step was done without them. Until that
 * is there, no form: for an entry of a list nothing else shows the answers it is about. */
export function MissedApproval({ id, children }: { id: string; children: ReactNode }) {
  const api = useBlocksApi();
  const request = id.replace(/^[a-z]+:/, "");
  const asked = useQuery({
    queryKey: ["app", "missing-approval", request],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/missing-approvals/{request}", { params: { path: { request } } });
      if (!data && response.status !== 404) throw new Error("no answer");
      return data ?? null;
    },
  });
  const found = asked.data;
  if (found === null) return children; // not asked any more: the form says so, and the steps are read again
  if (!found) return asked.isError ? <Failed message="Couldn't load what this approval is about." onRetry={() => void asked.refetch()} /> : <Loading />;
  const several = found.entries.length > 1;
  return (
    <>
      <Stack gap="xs" style={{ overflowWrap: "anywhere" }}>
        <Text size="sm">
          {found.why}. Release v{found.release_version} asks for it.
        </Text>
        {found.owed && (
          <Notice tone="warning" title="Details are missing too">
            {found.owed}. You can refuse it meanwhile.
          </Notice>
        )}
        {found.entries.map((e, i) => (
          <Paper key={i} withBorder p="sm" component="section" aria-label={e.label ?? "What was sent"}>
            {(several || e.label) && (
              <Text size="sm" fw={600}>
                {e.label ?? `Entry ${i + 1}`}
              </Text>
            )}
            {e.at && (
              <Text size="xs" c="dimmed">
                Sent by {e.by_name ?? "someone"}, {timeText(e.at)}
              </Text>
            )}
            {e.need > 1 && <Text size="sm">It lacks {e.need} approvals, each by another person.</Text>}
            {(several || e.label) &&  // the form shows a single one's answers, but not an item's
              Object.entries(e.values).map(([key, value]) => (
                <Text key={key} size="sm" component="div">
                  {found.labels[key] ?? key}: <FieldValue flow={undefined} field={key} value={value} type={found.types[key]} unit={found.units[key]} caseCode={found.case_code} />
                </Text>
              ))}
          </Paper>
        ))}
        {found.log
          .filter((x) => x.text)
          .map((x) => (
            <Text key={`${x.at}${x.status}`} size="sm" c="dimmed">
              {x.by_name ?? "A client admin"}: “{x.text}” ({dayText(x.at)})
            </Text>
          ))}
      </Stack>
      {children}
    </>
  );
}

/** In the inbox: the steps that are next for the reader in cases that wait for an approval. They can't be opened yet, so
 * they are no links. Nothing while it loads or fails. */
export function WaitingSteps({ flow, ui }: { flow?: string; ui: AppUi }) {
  const api = useBlocksApi();
  const headingId = useId();
  const found = useQuery({
    queryKey: ["app", "tasks", "waiting-approval"],
    queryFn: async () => (await api.GET("/app/missing-approvals/waiting")).data ?? [],
  });
  const rows = (found.data ?? []).filter((w) => !flow || w.flow === flow);
  if (rows.length === 0) return null;
  const flowName = (key: string) => (ui.flows.length > 1 ? ui.flows.find((f) => f.key === key)?.name : undefined);
  return (
    <Stack component="section" aria-labelledby={headingId} gap="xs">
      <Title order={3} size="h5" id={headingId}>
        Waiting for an approval
      </Title>
      <Stack component="ul" gap="xs" m={0} p={0} style={{ listStyle: "none" }}>
        {rows.map((w) => (
          <Paper key={`${w.case_code}:${w.stage}`} component="li" withBorder p="sm" bg="var(--mantine-color-default-hover)">
            <Group gap="sm" wrap="nowrap" align="flex-start">
              <Lock size={16} aria-hidden style={{ flexShrink: 0, marginTop: 3 }} />
              <Stack gap={2} miw={0}>
                <Group gap="xs">
                  <Text size="sm" fw={600}>
                    {w.step}
                  </Text>
                  <CaseCode code={w.case_code} business={w.business_code} />
                </Group>
                <Text size="sm">
                  Opens once {list(w.needs)} is given. {w.asked.length > 0 ? `Asked: ${w.asked.join(", ")}, since ${dayText(w.since)}.` : "A client admin has to say who decides."}
                </Text>
                <Text size="xs" c="dimmed">
                  {[flowName(w.flow), w.stage].filter(Boolean).join(" · ")}
                </Text>
              </Stack>
            </Group>
          </Paper>
        ))}
      </Stack>
    </Stack>
  );
}
