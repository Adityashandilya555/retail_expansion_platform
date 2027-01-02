// "Steps no one can take" on Needs attention (issue 423): open steps no active person can reach, one item per cause (a level
// nobody holds, a role without a holder, a named person or holder who left, an approval everyone did the work of), with Fix in People, Give to a person and
// Offer to a team. The API refuses a step the chosen person may not do and says why; the dialog shows it.
import { Accordion, Alert, Anchor, Button, Checkbox, Group, Modal, Select, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyInfo, TONE_COLORS, timeText } from "@zm/ui";
import { useState } from "react";
import { Link } from "react-router";
import { must } from "./People";
import { api } from "./session";

type Cause = components["schemas"]["UnreachableCause"];
type Done = components["schemas"]["UnreachableDone"];

export const UNREACHABLE = ["app", "admin", "attention", "unreachable"];

const count = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** Gives or offers the cause's checked steps; the steps the API refused stay listed with why. */
function Act({ cause, kind }: { cause: Cause; kind: "give" | "offer" }) {
  const queries = useQueryClient();
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<string[]>(cause.steps.map((s) => s.task_id));
  const [to, setTo] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<Done["refused"]>([]);
  const [failed, setFailed] = useState<string | undefined>();
  const people = useQuery({
    queryKey: ["people", "active"],
    queryFn: () => must(api.GET("/app/admin/users", { params: { query: { status: "active" } } })),
    enabled: open && kind === "give",
  });
  const departments = useQuery({ queryKey: ["departments"], queryFn: () => must(api.GET("/app/admin/departments")), enabled: open && kind === "offer" });
  const options =
    kind === "give"
      ? (people.data ?? []).map((p) => ({ value: p.id, label: p.name }))
      : (departments.data ?? []).flatMap((d) => d.levels.map((l) => ({ value: `${d.key}:${l.n}`, label: `${d.name} · L${l.n}` })));
  const close = () => {
    setOpen(false);
    setRefused([]);
    setFailed(undefined);
  };
  const send = async () => {
    if (!to) return;
    setBusy(true);
    setFailed(undefined);
    try {
      const [department, level] = to.split(":");
      const { data, error } =
        kind === "give"
          ? await api.POST("/app/admin/attention/unreachable/give", { body: { task_ids: picked, user_id: to, reason } })
          : await api.POST("/app/admin/attention/unreachable/offer", { body: { task_ids: picked, department: department ?? "", level: Number(level) } });
      if (!data) {
        setFailed(error?.errors?.map((e) => e.message).join(" ") || error?.detail || "Couldn't do it.");
        return;
      }
      await queries.invalidateQueries({ queryKey: UNREACHABLE });
      const name = options.find((o) => o.value === to)?.label ?? "";
      if (data.done.length > 0) notifyInfo(kind === "give" ? `Given to ${name}` : `Offered to ${name}`, count(data.done.length, "step"));
      if (data.refused.length === 0) close();
      else {
        setRefused(data.refused);
        setPicked(data.refused.map((r) => r.task_id)); // "Busy, try again": only what is left
      }
    } catch {
      setFailed("Couldn't do it."); // the network
    } finally {
      setBusy(false);
    }
  };
  const label = kind === "give" ? "Give to a person" : "Offer to a team";
  const nameOf = new Map(cause.steps.map((s) => [s.task_id, `${s.case_code}: ${s.step}`]));
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpen(true)} aria-label={`${label}: ${cause.label}`}>
        {label}
      </Button>
      <Modal opened={open} onClose={close} title={`${label}: ${cause.label}`}>
        <Stack gap="sm">
          <Checkbox.Group label="Steps" value={picked} onChange={setPicked}>
            <Stack gap={4} mt={4}>
              {cause.steps.map((s) => (
                <Checkbox key={s.task_id} value={s.task_id} label={nameOf.get(s.task_id)} />
              ))}
            </Stack>
          </Checkbox.Group>
          <Select
            label={kind === "give" ? "Person" : "Team"}
            placeholder={kind === "give" ? "Choose someone active" : "Choose a department and level"}
            data={options}
            value={to}
            onChange={setTo}
            searchable
          />
          {kind === "give" && <Textarea label="Reason" description="Shown in each case's activity" value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />}
          {refused.length > 0 && (
            <Alert color={TONE_COLORS.warning} title="Not moved">
              {refused.map((r) => (
                <Text key={r.task_id} size="sm">
                  {nameOf.get(r.task_id) ?? r.task_id}: {r.reason}
                </Text>
              ))}
            </Alert>
          )}
          {failed && (
            <Text size="sm" c={TONE_COLORS.error} role="alert">
              {failed}
            </Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              {refused.length > 0 ? "Close" : "Cancel"}
            </Button>
            <Button disabled={!to || picked.length === 0 || (kind === "give" && !reason.trim())} loading={busy} onClick={() => void send()}>
              {kind === "give" ? "Give" : "Offer"}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

export function Unreachable() {
  const found = useQuery({ queryKey: UNREACHABLE, queryFn: () => must(api.GET("/app/admin/attention/unreachable")) });
  const causes = found.data ?? [];
  return (
    <Stack gap="sm">
      <Title order={2} size="h4">
        Steps no one can take
      </Title>
      {found.isError ? (
        <Group gap="xs">
          <Text size="sm">Couldn't load the steps no one can take.</Text>
          <Button variant="default" size="compact-sm" onClick={() => void found.refetch()}>
            Retry
          </Button>
        </Group>
      ) : found.isPending ? null : causes.length === 0 ? (
        <Text size="sm" c="dimmed">
          Every open step has someone who can take it.
        </Text>
      ) : (
        <Accordion variant="separated" multiple transitionDuration={0}>
          {causes.map((c) => (
            <Accordion.Item key={c.key} value={c.key}>
              <Accordion.Control>
                <Text fw={600}>{c.label}</Text>
                <Text size="sm" c="dimmed">
                  {count(c.steps.length, "step")} at {count(c.sites, "site")}, waiting since {timeText(c.since)}
                </Text>
              </Accordion.Control>
              <Accordion.Panel>
                <Stack gap="sm">
                  <Group gap="xs">
                    {c.department && c.level !== null && c.level !== undefined && (
                      <Button component={Link} to={`/app/admin/people?department=${c.department}&level=${c.level}`} variant="default" size="compact-sm">
                        Fix in People
                      </Button>
                    )}
                    <Act cause={c} kind="give" />
                    <Act cause={c} kind="offer" />
                  </Group>
                  <Stack gap={2}>
                    {c.steps.map((s) => (
                      <Text key={s.task_id} size="sm">
                        <Anchor component={Link} to={`/app/cases/${s.case_code}`} size="sm">
                          {s.case_code}
                        </Anchor>{" "}
                        {s.stage ? `${s.stage}: ` : ""}
                        {s.step}, since {timeText(s.since)}
                      </Text>
                    ))}
                  </Stack>
                </Stack>
              </Accordion.Panel>
            </Accordion.Item>
          ))}
        </Accordion>
      )}
    </Stack>
  );
}
