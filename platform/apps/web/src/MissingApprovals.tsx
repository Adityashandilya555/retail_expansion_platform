// "Approval missing" on Needs attention (issue 844): sites that did a step before a release added an approval to it, one
// item per approval with its sites. For the ticked sites the admin asks whoever the release names, asks another level or
// person, or lets them go on without it, with a reason. One site the API refuses doesn't stop the others: it stays, with why.
import { Accordion, Alert, Anchor, Button, Checkbox, Group, Modal, Select, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { dayText, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { must } from "./People";
import { api } from "./session";

type Listed = components["schemas"]["MissingApprovalAttention"];
type Answered = components["schemas"]["ApprovalAnsweredOut"][];
type To = components["schemas"]["ApproverIn"];

export const MISSING_APPROVALS = ["app", "admin", "attention", "missing-approvals"];

const count = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** Why it is listed, for one site. */
function why({ cause, request, working_days }: Listed): string {
  const asked = request.asked.join(", ");
  if (cause === "to_choose") {
    if (request.entries.length === 0) return "Its step was never done, so there is nothing to approve. Open the site to go back to it, or let it go on without";
    return asked ? `Nobody has been asked. The release names ${asked}` : "Nobody has been asked, and the release names nobody who can";
  }
  if (cause === "refused") {
    const last = request.log.at(-1);
    return `Refused by ${last?.by_name ?? "the approver"}${last?.text ? `: “${last.text}”` : ""}`;
  }
  if (cause === "nobody") return `Asked of ${asked || "someone who left"}, and nobody there can decide it`;
  if (cause === "late") return `Asked of ${asked}, waiting ${count(working_days, "working day")}`;
  return "The site waits for it, and the answers it is about can't be read";
}

const holdsUp = (names: string[]) => (names.length > 0 ? `before ${names.join(" and ")}` : "before the site finishes");

/** The most sites the API takes at once (`MANY` in approval_requests.py). */
const AT_ONCE = 100;

/** Sends the ticked sites, in as many calls as it takes: true when all went; else `refused` holds the ones not done, with why. */
function useSend(ids: string[], codeOf: Map<string, string>) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string[]>([]);
  const send = async (call: (ids: string[]) => Promise<{ data?: Answered; error?: { detail: string | null } }>, said: string): Promise<boolean> => {
    setBusy(true);
    setRefused([]);
    const not: string[] = [];
    let went = 0;
    try {
      for (let i = 0; i < ids.length; i += AT_ONCE) {
        const { data, error } = await call(ids.slice(i, i + AT_ONCE));
        if (!data) {
          not.push(error?.detail ?? "Couldn't do it.");
          break;
        }
        went += data.filter((a) => !a.problem).length;
        not.push(...data.flatMap((a) => (a.problem ? [`${a.case_code ?? codeOf.get(a.id) ?? "A site"}: ${a.problem}`] : [])));
      }
    } catch {
      not.push("Couldn't do it."); // the network
    }
    if (went > 0) {
      notifyInfo(said, count(went, "site"));
      await queries.invalidateQueries({ queryKey: MISSING_APPROVALS });
    }
    setRefused(not);
    setBusy(false);
    return not.length === 0;
  };
  return { busy, refused, send, clear: () => setRefused([]) };
}

function Refused({ lines }: { lines: string[] }) {
  if (lines.length === 0) return null;
  return (
    <Alert color={TONE_COLORS.warning} title="Not done" role="alert">
      {lines.map((l) => (
        <Text key={l} size="sm">
          {l}
        </Text>
      ))}
    </Alert>
  );
}

function Dialog({ title, opened, close, sending, ready, action, children }: { title: string; opened: boolean; close: () => void; sending: boolean; ready: boolean; action: { label: string; run: () => void }; children: ReactNode }) {
  return (
    <Modal opened={opened} onClose={close} title={title}>
      <Stack gap="sm">
        {children}
        <Group justify="flex-end">
          <Button variant="default" onClick={close}>
            Cancel
          </Button>
          <Button disabled={!ready} loading={sending} onClick={action.run}>
            {action.label}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

type Acting = { name: string; ids: string[]; codeOf: Map<string, string> };

function AskAnother({ name, ids, codeOf }: Acting) {
  const [opened, setOpened] = useState(false);
  const [to, setTo] = useState<string | null>(null);
  const sending = useSend(ids, codeOf);
  const close = () => {
    setOpened(false);
    setTo(null);
    sending.clear();
  };
  // of more sites, whom the first may ask: a site whose own people can't be asked says so when it is sent
  const first = ids.slice(0, AT_ONCE);
  const found = useQuery({
    queryKey: [...MISSING_APPROVALS, "choices", first],
    queryFn: () => must(api.POST("/app/admin/missing-approvals/choices", { body: { ids: first } })),
    enabled: opened,
  });
  const people = found.data?.people ?? [];
  const groups = found.data?.groups ?? [];
  const options = new Map<string, { label: string; to: To }>([
    ...groups.map((g) => [g.role ? `role:${g.role}` : `level:${g.department}:${g.level}`, { label: `${g.label} (${g.people})`, to: g.role ? { role: g.role } : { department: g.department, level: g.level } }] as const),
    ...people.map((p) => [`user:${p.id}`, { label: p.why_not ? `${p.name}: ${p.why_not}` : p.name, to: { user: p.id } }] as const),
  ]);
  const item = (value: string, disabled = false) => ({ value, label: options.get(value)?.label ?? value, disabled });
  const picked = to ? options.get(to) : undefined;
  const ask = async () => {
    if (picked && (await sending.send((some) => api.POST("/app/admin/missing-approvals/ask", { body: { ids: some, to: picked.to } }), `Asked ${picked.label}`))) close();
  };
  return (
    <>
      <Button variant="default" size="compact-sm" disabled={ids.length === 0} onClick={() => setOpened(true)} aria-label={`Ask another level or person: ${name}`}>
        Ask another level or person
      </Button>
      <Dialog
        title={`Ask for ${name}`}
        opened={opened}
        close={close}
        sending={sending.busy}
        ready={picked !== undefined}
        action={{ label: "Ask", run: () => void ask() }}
      >
        <Text size="sm">For {count(ids.length, "site")}. Whoever did the work can&apos;t approve it, so they can&apos;t be picked.</Text>
        {found.isError ? (
          <Text size="sm" role="alert">
            Couldn&apos;t load whom you can ask.
          </Text>
        ) : (
          <Select
            label="Ask"
            placeholder={found.isPending ? "Loading…" : "Choose a level, a role or a person"}
            searchable
            value={to}
            onChange={setTo}
            data={[
              { group: "Levels and roles", items: groups.map((g) => item(g.role ? `role:${g.role}` : `level:${g.department}:${g.level}`)) },
              { group: "People", items: [...people].sort((a, b) => Number(a.why_not !== null) - Number(b.why_not !== null)).map((p) => item(`user:${p.id}`, p.why_not !== null)) },
            ]}
          />
        )}
        <Refused lines={sending.refused} />
      </Dialog>
    </>
  );
}

function Waive({ name, ids, codeOf }: Acting) {
  const [opened, setOpened] = useState(false);
  const [reason, setReason] = useState("");
  const sending = useSend(ids, codeOf);
  const close = () => {
    setOpened(false);
    setReason("");
    sending.clear();
  };
  const waive = async () => {
    if (await sending.send((some) => api.POST("/app/admin/missing-approvals/waive", { body: { ids: some, reason: reason.trim() } }), "Goes on without the approval")) close();
  };
  return (
    <>
      <Button variant="default" size="compact-sm" disabled={ids.length === 0} onClick={() => setOpened(true)} aria-label={`Go on without it: ${name}`}>
        Go on without it
      </Button>
      <Dialog
        title={`Go on without ${name}`}
        opened={opened}
        close={close}
        sending={sending.busy}
        ready={reason.trim() !== ""}
        action={{ label: "Go on without it", run: () => void waive() }}
      >
        <Text size="sm">For {count(ids.length, "site")}. This can&apos;t be undone.</Text>
        <Textarea label="Reason" description="Shown on each site's page with your name" required maxLength={500} value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
        <Refused lines={sending.refused} />
      </Dialog>
    </>
  );
}

/** One approval a release added, with the sites that lack it. */
function Approval({ sites }: { sites: Listed[] }) {
  const [unticked, setUnticked] = useState<string[]>([]);
  const first = sites[0]?.request;
  const codeOf = new Map(sites.map((s) => [s.request.id, s.request.case_code]));
  const ids = [...codeOf.keys()].filter((id) => !unticked.includes(id));
  const sending = useSend(ids, codeOf);
  if (!first) return null;
  const asked = first.asked.join(", ");
  // one button for all only when the release names the same people for all: it is worked out for each site
  const same = sites.every((s) => !s.request.chosen && s.request.asked.join(", ") === asked);
  return (
    <Stack gap="sm">
      <Checkbox.Group label="Sites" value={ids} onChange={(now) => setUnticked([...codeOf.keys()].filter((id) => !now.includes(id)))}>
        <Stack gap="xs" mt={4}>
          {sites.map((s) => (
            <Group key={s.request.id} gap="xs" wrap="nowrap" align="flex-start">
              <Checkbox value={s.request.id} aria-label={s.request.case_code} mt={2} />
              <Stack gap={0} miw={0} style={{ overflowWrap: "anywhere" }}>
                <Group gap="xs">
                  <Anchor component={Link} to={`/app/cases/${encodeURIComponent(s.request.case_code)}`} size="sm" fw={600}>
                    {s.request.case_code}
                  </Anchor>
                  {s.request.business_code && (
                    <Text span size="xs" c="dimmed">
                      {s.request.business_code}
                    </Text>
                  )}
                </Group>
                <Text size="sm">{why(s)}.</Text>
                <Text size="xs" c="dimmed">
                  {s.now.length > 0 ? `Now in ${s.now.join(" and ")}` : "Waiting"}. Needed {holdsUp(s.request.waits_before)}, since {dayText(s.request.since)}
                </Text>
              </Stack>
            </Group>
          ))}
        </Stack>
      </Checkbox.Group>
      <Group gap="xs">
        <Button size="compact-sm" disabled={ids.length === 0} loading={sending.busy} onClick={() => void sending.send((some) => api.POST("/app/admin/missing-approvals/ask", { body: { ids: some } }), "Asked")}>
          {same && asked ? `Ask ${asked}` : "Ask whom the release names"}
        </Button>
        <AskAnother name={first.name} ids={ids} codeOf={codeOf} />
        <Waive name={first.name} ids={ids} codeOf={codeOf} />
      </Group>
      {sites.some((s) => s.cause === "refused") && (
        <Text size="sm" c="dimmed">
          To have a refused site&apos;s step done again, or to close the site, open it.
        </Text>
      )}
      <Refused lines={sending.refused} />
    </Stack>
  );
}

export function MissingApprovals() {
  const found = useQuery({ queryKey: MISSING_APPROVALS, queryFn: () => must(api.GET("/app/admin/attention/missing-approvals")) });
  const byApproval = new Map<string, Listed[]>();
  for (const l of found.data ?? []) {
    const key = `${l.request.flow}:${l.request.step}:${l.request.release_version}`;
    byApproval.set(key, [...(byApproval.get(key) ?? []), l]);
  }
  return (
    <Stack gap="sm">
      <Title order={2} size="h4">
        Approval missing
      </Title>
      {found.isError ? (
        <Group gap="xs">
          <Text size="sm">Couldn&apos;t load the missing approvals.</Text>
          <Button variant="default" size="compact-sm" onClick={() => void found.refetch()}>
            Retry
          </Button>
        </Group>
      ) : found.isPending ? null : byApproval.size === 0 ? (
        <Text size="sm" c="dimmed">
          No missing approval needs you.
        </Text>
      ) : (
        <Accordion variant="separated" multiple transitionDuration={0}>
          {[...byApproval].map(([key, sites]) => (
            <Accordion.Item key={key} value={key}>
              <Accordion.Control>
                <Text fw={600}>{sites[0]?.request.name}</Text>
                <Text size="sm" c="dimmed">
                  Added by v{sites[0]?.request.release_version} · {count(sites.length, "site")}
                </Text>
              </Accordion.Control>
              <Accordion.Panel>
                <Approval sites={sites} />
              </Accordion.Panel>
            </Accordion.Item>
          ))}
        </Accordion>
      )}
    </Stack>
  );
}
