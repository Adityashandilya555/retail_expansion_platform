// `/app/admin/attention` (#245, #261): the cases a failed step holds up, for the client admin, with Retry, and for a
// connector's step Do it by hand. The nav badge (Shell.tsx) counts them. Below them, the steps no one can take (issue 423,
// Unreachable.tsx), the sites on an older release (issue 434, ReleaseChange.tsx) and the stuck missing details (issue 424,
// MissingDetails.tsx). A fixed route of the shell, loaded only when opened.
import { Anchor, Button, Group, Modal, Stack, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { PlainInput, Replaced, type Overwrite } from "@zm/blocks";
import { DataTable, notifyError, notifyInfo, PageHeader, timeText } from "@zm/ui";
import { useState } from "react";
import { Link } from "react-router";
import { must } from "./People";
import { api } from "./session";
import { MissingApprovals } from "./MissingApprovals";
import { MissingDetails } from "./MissingDetails";
import { MyAttentionList } from "./MyAttention";
import { ReleaseChange } from "./ReleaseChange";
import { Unreachable } from "./Unreachable";

type Item = components["schemas"]["AttentionItem"];

const KEY = ["app", "admin", "attention"];
/** A retry runs at once: one that fails again is back within this. */
const POLL_MS = 10_000;

// issue 446: a step the engine took whose details failed to save; Retry saves them again
// issue 756: a step the engine refused when someone sent it: nothing to retry, they send it again
// issue 546: a stage (issue 548: or a step) waiting for a step or stage that failed
const what = (i: Item) => (i.kind === "waiting" ? `${i.step ? `${i.step} waits` : "Waits"} for someone to start it` : i.kind === "unsaved" ? `${i.step}: its details weren't saved` : i.kind === "refused" ? `${i.step} couldn't be sent` : i.kind === "replaced" ? `${i.overwrite?.label}: one answer replaced another` : i.kind === "unheard" ? `${i.step}: its case ended, but this one can't go on` : i.step ? `${i.step} didn't finish` : "Couldn't start");

function Retry({ item }: { item: Item }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const retry = async () => {
    setBusy(true);
    try {
      const { error, response } = await api.POST("/app/admin/attention/{incident}/retry", { params: { path: { incident: item.id } } });
      if (response.ok) notifyInfo("Trying again", `${item.case_code} moves on if it works. If it fails again, it comes back to this list.`);
      else if (response.status !== 404) return notifyError(error?.detail ?? "Couldn't retry."); // 404: someone retried it already
      await queries.invalidateQueries({ queryKey: KEY });
    } catch {
      notifyError("Couldn't retry."); // the network
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="default" size="compact-sm" loading={busy} onClick={() => void retry()} aria-label={`Retry ${item.case_code}`}>
      Retry
    </Button>
  );
}

/** Issue 546: a stage that waits for what can't happen any more, started by hand. */
function StartAnyway({ item }: { item: Item }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const start = async () => {
    setBusy(true);
    try {
      const { error, response } = await api.POST("/app/admin/attention/{instance}/start", {
        params: { path: { instance: item.id } },
        body: { stage: item.start ?? "" },
      });
      if (response.ok) notifyInfo("Started", `${item.step ?? item.stage} starts for ${item.case_code}.`);
      else notifyError(error?.detail ?? "Couldn't start it."); // e.g. it started meanwhile, or the case is on hold
      await queries.invalidateQueries({ queryKey: KEY });
    } catch {
      notifyError("Couldn't start it."); // the network
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="default" size="compact-sm" loading={busy} onClick={() => void start()} aria-label={`Start ${item.step ?? item.stage} anyway: ${item.case_code}`}>
      Start anyway
    </Button>
  );
}

/** Issue 644: nothing is stuck; two people answered at once, and a rule goes by the answer. Corrected on the case's page. */
function AnswerReplaced({ item, o }: { item: Item; o: Overwrite }) {
  const queries = useQueryClient();
  const accept = async () => {
    try {
      const { error, response } = await api.POST("/app/cases/{code}/overwrites/{review}/accept", { params: { path: { code: item.case_code, review: o.id } }, body: { seen: o.seen } });
      if (response.ok) notifyInfo("Accepted", `${o.label} of ${item.case_code} stays as it is.`);
      else notifyError(error?.detail ?? "Couldn't accept it.");
      await queries.invalidateQueries({ queryKey: KEY });
    } catch {
      notifyError("Couldn't accept it."); // the network
    }
  };
  return <Replaced o={o} accept={accept} more={<Anchor component={Link} to={`/app/cases/${item.case_code}`} size="sm">Correct it on the case</Anchor>} />;
}

/** Do a connector's step instead of it: the values it would have filled, saved as the admin's own submission. */
function ByHand({ item, fields }: { item: Item; fields: NonNullable<Item["by_hand"]> }) {
  const queries = useQueryClient();
  const blank = () => Object.fromEntries(fields.filter((f) => f.type === "yes_no").map((f) => [f.key, false])) as Record<string, unknown>;
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState(blank);
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const close = () => {
    setOpen(false);
    setValues(blank());
    setRefused(undefined);
  };
  const send = async () => {
    setSending(true);
    setRefused(undefined);
    try {
      const { error, response } = await api.POST("/app/admin/attention/{incident}/by-hand", {
        params: { path: { incident: item.id } },
        body: { values: values as Record<string, never> },
      });
      if (!response.ok) {
        setRefused(error?.errors?.map((e) => e.message).join(" ") || error?.detail || "Couldn't save it.");
        return;
      }
      notifyInfo("Done by hand", `${item.case_code} moves on.`);
      close();
      await queries.invalidateQueries({ queryKey: KEY });
    } catch {
      setRefused("Couldn't save it."); // the network
    } finally {
      setSending(false);
    }
  };
  const missing = fields.some((f) => values[f.key] === undefined);
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpen(true)} aria-label={`Do it by hand: ${item.case_code}`}>
        Do it by hand
      </Button>
      <Modal opened={open} onClose={close} title={`${item.step}: ${item.case_code}`}>
        <Stack gap="sm">
          <Text size="sm">
            {fields.length > 0
              ? "Do this step yourself in the other system, then enter what it gave. It is saved as your work and the case moves on."
              : "Do this step yourself, then mark it done. It is saved as your work and the case moves on."}
          </Text>
          {fields.map((f) => (
            <PlainInput key={f.key} f={f} value={values[f.key]} set={(v) => setValues((was) => ({ ...was, [f.key]: v }))} />
          ))}
          {refused && (
            <Text size="sm" c="red" role="alert">
              {refused}
            </Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button disabled={missing} loading={sending} onClick={() => void send()}>
              Mark done
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

export function Attention() {
  const found = useQuery({
    queryKey: KEY,
    queryFn: () => must(api.GET("/app/admin/attention")),
    refetchInterval: POLL_MS,
  });
  const extended = useQuery({ queryKey: [...KEY, "more-time"], queryFn: () => must(api.GET("/app/admin/attention/more-time")) });
  return (
    <Stack gap="lg">
      <PageHeader title="Needs attention" description="What waits for you, then cases that can't move because an automatic step failed, or what a stage waits for can't happen any more, and answers one person replaced for another, the longest wait first." />
      <MyAttentionList />
      {extended.data && extended.data.open + extended.data.month > 0 && (
        <Text size="sm" c="dimmed">
          Given more time: {extended.data.month} {extended.data.month === 1 ? "step" : "steps"} in the last 30 days, {extended.data.open} open now.
        </Text>
      )}
      <DataTable
        caption="Stuck cases"
        rows={found.data ?? []}
        rowKey={(i) => `${i.id} ${i.start ?? ""}`}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the stuck cases." : null}
        onRetry={() => void found.refetch()}
        emptyText="Nothing is stuck"
        columns={[
          {
            key: "case_code",
            header: "Case",
            render: (i) => (
              <Anchor component={Link} to={`/app/cases/${i.case_code}`} size="sm" style={{ whiteSpace: "nowrap" }}>
                {i.case_code}
              </Anchor>
            ),
          },
          { key: "stage", header: "Stage", render: (i) => i.stage ?? "" },
          {
            key: "step",
            header: "What happened",
            render: (i) => (
              <>
                {what(i)}
                {i.overwrite ? (
                  <AnswerReplaced item={i} o={i.overwrite} />
                ) : (
                  <Text size="sm" c="dimmed">
                    {i.message ?? "If a retry doesn't help, the platform team can see why."}
                  </Text>
                )}
              </>
            ),
          },
          { key: "since", header: "Since", render: (i) => timeText(i.since) },
          {
            key: "retry",
            header: "Action",
            render: (i) => (
              <Group gap="xs" wrap="nowrap">
                {i.start ? <StartAnyway item={i} /> : i.kind !== "refused" && i.kind !== "unheard" && i.kind !== "replaced" && <Retry item={i} />}
                {i.by_hand && <ByHand item={i} fields={i.by_hand} />}
              </Group>
            ),
          },
        ]}
      />
      <Unreachable />
      <ReleaseChange />
      <MissingApprovals />
      <MissingDetails />
    </Stack>
  );
}
