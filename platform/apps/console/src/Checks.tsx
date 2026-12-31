// The build phases' checks of one client (issue 539): what stops a Publish or a Release to client, passed here with a
// reason or fixed in the draft. The server decides what stops (zm_api/checks.py); a pass is for exactly the problems on
// screen, so a new one asks again. Only this console can pass a check: an assistant may only read them.
import { Anchor, Button, Group, List, NativeSelect, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type CheckOut = components["schemas"]["CheckOut"];
type SettingOut = components["schemas"]["SettingOut"];
export type Step = "publish" | "release";

const SHOWN = 3;
/** The Rehearse phase: from here on a check is about going live, not about the draft. */
const REHEARSE = 8;
/** The engine check's reason goes with the Publish it is for, not with a pass. */
export const ENGINE = "sandbox_engine";

/** A section of the client page: its tab, and its element's id there. */
export type Place = { tab: "overview" | "configure" | "rehearsal"; id?: string };
/** Opens a section of the client page. */
export type Go = (to: Place) => void;

/** Where each check that Release to client asks is fixed; one not named here is fixed in the draft. */
const FIX: Record<string, { label: string; to: Place }> = {
  not_published: { label: "Open Releases", to: { tab: "overview", id: "releases" } },
  draft_unpublished: { label: "Open Releases", to: { tab: "overview", id: "releases" } },
  rehearsal_case: { label: "Open the members, to use the app as one", to: { tab: "rehearsal", id: "members" } },
  step_nobody: { label: "Open the members", to: { tab: "rehearsal", id: "members" } },
  role_holder: { label: "Open the members", to: { tab: "rehearsal", id: "members" } },
  connection_unset: { label: "Open Connections", to: { tab: "overview", id: "connections" } },
  connection_test: { label: "Open Connections", to: { tab: "overview", id: "connections" } },
  event_secret_unset: { label: "Open Events", to: { tab: "overview", id: "events" } },
  email_unset: { label: "See what's missing", to: { tab: "overview", id: "email" } },
  email_unchecked: { label: "See the mail held back", to: { tab: "rehearsal", id: "outbox" } },
};
const IN_DRAFT: { label: string; to: Place } = { label: "Open Configure", to: { tab: "configure" } };
/** Not fixed before Release: what to do instead of a link. */
const NOTE: Record<string, string> = {
  real_person:
    "People added during a rehearsal are test users, and Release removes them. Real people can be invited only after Release: invite someone for each of these then.",
};

function Fix({ rule, go }: { rule: string; go: Go }) {
  const { label, to } = FIX[rule] ?? IN_DRAFT;
  if (NOTE[rule]) return <Text size="sm">{NOTE[rule]}</Text>;
  return (
    <Anchor component="button" type="button" size="sm" ta="start" onClick={() => go(to)}>
      {label}
    </Anchor>
  );
}

const said = (e: unknown, fallback: string) => (e instanceof Error && e.message !== "Request failed" ? e.message : fallback);

export function useChecks(clientId: string, step: Step, enabled = true) {
  return useQuery({
    queryKey: ["checks", clientId, step],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/checks", { params: { path: { client_id: clientId }, query: { step } } })),
    enabled,
    staleTime: 0,
  });
}

/** Why a step may go on although a check stopped it: the one field for every check's reason. */
export function Reason({ label, description, value, onChange }: { label: string; description: string; value: string; onChange: (v: string) => void }) {
  return <Textarea label={label} description={description} maxLength={500} autosize value={value} onChange={(e) => onChange(e.currentTarget.value)} />;
}

function Problems({ check }: { check: CheckOut }) {
  const [all, setAll] = useState(false);
  const shown = all ? check.problems : check.problems.slice(0, SHOWN);
  return (
    <>
      <List size="sm" aria-label={check.title}>
        {shown.map((p, i) => (
          <List.Item key={i}>{p}</List.Item>
        ))}
      </List>
      {check.problems.length > SHOWN && (
        <Button variant="subtle" size="compact-sm" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${check.problems.length}`}
        </Button>
      )}
    </>
  );
}

function Stopped({ clientId, step, check, go }: { clientId: string; step: Step; check: CheckOut; go?: Go }) {
  const queries = useQueryClient();
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);

  async function pass() {
    setBusy(true);
    setFailed(null);
    try {
      await must(
        api.PUT("/owner/clients/{client_id}/checks/{rule}/pass", {
          params: { path: { client_id: clientId, rule: check.rule } },
          body: { step, seen: check.seen, reason: reason.trim() },
        }),
      );
      setAsking(false);
      setReason("");
    } catch (e) {
      setFailed(said(e, "Couldn't pass the check."));
    } finally {
      // after a refusal too: the problems changed, so show them as they are now
      await queries.invalidateQueries({ queryKey: ["checks", clientId] });
      setBusy(false);
    }
  }

  return (
    <Stack gap={4} role="group" aria-label={`${check.title} (${check.phase_name})`}>
      <Group justify="space-between" wrap="nowrap">
        <Text size="sm" fw={600}>
          {check.title}
        </Text>
        {check.passable && !asking && (
          <Button variant="default" size="compact-sm" onClick={() => setAsking(true)} aria-label={`Pass: ${check.title}`}>
            Pass…
          </Button>
        )}
      </Group>
      <Problems check={check} />
      {go && <Fix rule={check.rule} go={go} />}
      {asking && (
        <>
          <Reason label="Why may it go on?" description="Kept with the release, and shown here until it is fixed." value={reason} onChange={setReason} />
          <Group justify="flex-end" gap="xs">
            <Button variant="default" size="compact-sm" onClick={() => setAsking(false)}>
              Keep it stopped
            </Button>
            <Button size="compact-sm" loading={busy} disabled={!reason.trim()} onClick={() => void pass()}>
              Pass with this reason
            </Button>
          </Group>
        </>
      )}
      {failed && (
        <Text size="sm" role="alert">
          {failed}
        </Text>
      )}
    </Stack>
  );
}

function Passed({ checks }: { checks: CheckOut[] }) {
  const passes = checks.flatMap((c) => c.passed.map((p) => ({ ...p, title: c.title })));
  if (passes.length === 0) return null;
  return (
    <Stack gap={4}>
      <Text size="sm" fw={600}>
        Passed, still to fix
      </Text>
      <List size="sm" aria-label="Passed checks">
        {passes.map((p, i) => (
          <List.Item key={i}>{`${p.title}: ${p.summary}. Passed by ${p.by_name}: ${p.reason}`}</List.Item>
        ))}
      </List>
    </Stack>
  );
}

/** What was found about going live, but only warns. */
function Told({ checks, go }: { checks: CheckOut[]; go: Go }) {
  const left = checks.filter((c) => !c.stops && c.problems.length > 0 && c.phase >= REHEARSE);
  if (left.length === 0) return null;
  return (
    <Notice tone="warning" title="Good to know before you release">
      <Stack gap="sm">
        {left.map((c) => (
          <Stack key={c.rule} gap={4} role="group" aria-label={`${c.title} (${c.phase_name})`}>
            <Text size="sm" fw={600}>
              {c.title}
            </Text>
            <Problems check={c} />
            <Fix rule={c.rule} go={go} />
          </Stack>
        ))}
      </Stack>
    </Notice>
  );
}

/** What was found about the draft that doesn't stop Publish: a page that won't work well (issue 730), a missing status. */
function Warned({ checks }: { checks: CheckOut[] }) {
  const left = checks.filter((c) => !c.stops && c.problems.length > 0 && c.phase < REHEARSE && c.rule !== ENGINE);
  if (left.length === 0) return null;
  return (
    <Notice tone="warning" title="Worth a look, but doesn't stop Publish">
      <Stack gap="sm">
        {left.map((c) => (
          <Stack key={c.rule} gap={4} role="group" aria-label={`${c.title} (${c.phase_name})`}>
            <Text size="sm" fw={600}>
              {c.title}
            </Text>
            <Problems check={c} />
          </Stack>
        ))}
      </Stack>
    </Notice>
  );
}

/** What stops the step, each with its Pass, then what was passed. `checks`: `useChecks`' answer. With `go` (Release), each
 * check links to where it is fixed, and those about going live that only warn are listed too; Publish lists the ones about
 * the draft that only warn. */
export function StepChecks({ clientId, step, checks, go }: { clientId: string; step: Step; checks: CheckOut[]; go?: Go }) {
  const stopped = checks.filter((c) => c.stops && c.rule !== ENGINE);
  return (
    <>
      {stopped.length > 0 && (
        <Notice tone="error" title={step === "publish" ? "Stops this Publish" : "Stops this release"}>
          <Stack gap="sm">
            {stopped.map((c) => (
              <Stopped key={c.rule} clientId={clientId} step={step} check={c} go={go} />
            ))}
          </Stack>
        </Notice>
      )}
      {go ? <Told checks={checks} go={go} /> : <Warned checks={checks} />}
      <Passed checks={checks} />
    </>
  );
}

/** The client page's Build checks: what was passed and still is to fix, and which checks stop or only warn. */
export function BuildChecks({ clientId }: { clientId: string }) {
  const queries = useQueryClient();
  const checks = useChecks(clientId, "publish");
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState<string | null>(null);
  /** The check being turned down, which needs a reason. */
  const [down, setDown] = useState<SettingOut | null>(null);
  const [reason, setReason] = useState("");

  async function set(s: SettingOut, mode: "stop" | "warn", why?: string) {
    setSaving(s.rule);
    try {
      await must(
        api.PUT("/owner/clients/{client_id}/checks/{rule}/setting", {
          params: { path: { client_id: clientId, rule: s.rule } },
          body: { mode, reason: why },
        }),
      );
      setDown(null);
      setReason("");
    } catch (e) {
      notifyError(said(e, "Couldn't change the check."));
    } finally {
      await queries.invalidateQueries({ queryKey: ["checks", clientId] });
      setSaving(null);
    }
  }

  const found = checks.data?.checks ?? [];
  const stops = found.filter((c) => c.stops);
  return (
    <Stack gap="sm">
      <Group justify="space-between">
        <Title order={2} size="h3">
          Build checks
        </Title>
        <Button variant="default" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? "Hide the settings" : "Choose what stops"}
        </Button>
      </Group>
      <Text size="sm">
        {checks.isError
          ? "Couldn't check the draft; Publish checks it again."
          : checks.isPending
            ? "Checking the draft…"
            : stops.length
              ? `Publish is stopped by: ${stops.map((c) => c.title).join(", ")}.`
              : "Nothing stops Publish."}
      </Text>
      <Warned checks={found} />
      <Passed checks={found} />
      {open && (
        <DataTable<SettingOut>
          caption="Build check settings"
          rows={checks.data?.settings ?? []}
          rowKey={(s) => s.rule}
          loading={checks.isPending}
          emptyText="No checks"
          columns={[
            { key: "phase", header: "Phase", render: (s) => `${s.phase}. ${s.phase_name}` },
            { key: "title", header: "Check" },
            {
              key: "mode",
              header: "When it finds something",
              render: (s) => (
                <NativeSelect
                  aria-label={`${s.title}: when it finds something`}
                  size="xs"
                  value={s.mode}
                  disabled={saving !== null}
                  description={s.reason}
                  onChange={(e) => {
                    const mode = e.currentTarget.value === "stop" ? "stop" : "warn";
                    if (mode === "warn" && s.default === "stop") setDown(s);
                    else void set(s, mode);
                  }}
                  data={[
                    { value: "stop", label: s.default === "stop" ? "Stop (default)" : "Stop" },
                    { value: "warn", label: s.default === "warn" ? "Warn (default)" : "Warn" },
                  ]}
                />
              ),
            },
          ]}
        />
      )}
      {open && down && (
        <Stack gap={4} role="group" aria-label={`Only warn: ${down.title}`}>
          <Reason
            label={`Why may "${down.title}" only warn?`}
            description="Kept with every release that goes out with a problem it would have stopped."
            value={reason}
            onChange={setReason}
          />
          <Group justify="flex-end" gap="xs">
            <Button variant="default" size="compact-sm" onClick={() => setDown(null)}>
              Keep it stopping
            </Button>
            <Button size="compact-sm" loading={saving !== null} disabled={!reason.trim()} onClick={() => void set(down, "warn", reason.trim())}>
              Only warn, for this reason
            </Button>
          </Group>
        </Stack>
      )}
    </Stack>
  );
}
