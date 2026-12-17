// Running sites on older releases (#66, blueprint §11): the impact screen, then the owner's confirmed move to the
// active release. Nothing moves until the owner confirms; Operaton runs the move in batches, and this polls the move
// until it finished (reading it records the cases that moved). A release published with "Move running sites" has the
// worker move them instead (issue 333): such a move has no owner ("Moved automatically on publish"). A moved site never
// runs the new steps before the point it was at; they are listed per site with a "Reopen stage" repair, those its own
// rule would skip anyway only on request (#367). A changed rule a site passed that would decide otherwise now (issue
// 366) is settled per site before it moves: keep what was decided, or reopen the stage once it moved.
import { Button, Checkbox, Group, Menu, Modal, Radio, Stack, Switch, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError, notifyInfo, RepairDialog, StatusPill } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type RunningOut = components["schemas"]["RunningOut"];
type FromReleaseOut = components["schemas"]["FromReleaseOut"];
type MoveOut = components["schemas"]["MoveOut"];
type SkippedStepOut = components["schemas"]["SkippedStepOut"];
type RecheckOut = components["schemas"]["RecheckOut"];
type Choice = "keep" | "reopen";

const CHANGED: Record<RecheckOut["kind"], string> = {
  decision: "Decision changed",
  route: "Route changed",
  skip_if: "Step rule changed",
  run_if: "Stage rule changed",
  approval: "Approval rule changed",
  rule_table: "Rule table changed",
};

/** A changed rule a site passed (issue 366), as the owner reads it. */
export function changedLine(r: RecheckOut): string {
  return `${CHANGED[r.kind]}: was ${r.was}, now ${r.now}`;
}

/** The skipped steps shown: by default only those that would run for the site (#367). */
export function shownSteps(steps: SkippedStepOut[], all: boolean): SkippedStepOut[] {
  return all ? steps : steps.filter((s) => s.would_run !== false); // an older API sends none: it runs
}

/** What a site's changed decisions are, as the owner chose on them: a choice made on other decisions (a refetch after
 * another publish) no longer settles these. */
export function decisionsOf(to: number, c: RunningOut): string {
  return JSON.stringify([to, c.rechecks ?? []]);
}

/** One line for a move, as the owner reads it. */
export function moveLine(m: MoveOut): string {
  const what = `v${m.from_version} → v${m.to_version}, ${m.cases} ${m.cases === 1 ? "site" : "sites"}`;
  if (m.status === "running") {
    const total = m.batches.reduce((n, b) => n + b.total, 0);
    const done = m.batches.reduce((n, b) => n + b.completed, 0);
    return `Moving ${what}: ${done} of ${total} steps done`;
  }
  if (m.status === "failed") return `Move ${what} stopped: ${m.moved ?? 0} moved; Operaton kept the jobs it couldn't run`;
  return `Moved ${what}: ${m.moved ?? 0} on v${m.to_version} now`;
}

/** Who started a move: nobody for the worker's move on publish (issue 333). */
export function startedBy(m: MoveOut): string | null {
  return m.started_by ? null : m.status === "running" ? "Moving automatically on publish" : "Moved automatically on publish";
}

/** A site's skipped steps by stage, in flow order: one "Reopen stage" each (issue 333). */
export function byStage(steps: SkippedStepOut[]): { stage: string; stageName: string; line: string }[] {
  const out = new Map<string, { stage: string; stageName: string; names: string[] }>();
  for (const s of steps) {
    const found = out.get(s.stage) ?? { stage: s.stage, stageName: s.stage_name, names: [] };
    found.names.push(s.name);
    out.set(s.stage, found);
  }
  return [...out.values()].map((g) => ({ stage: g.stage, stageName: g.stageName, line: g.names.map((n) => `${n} (${g.stageName})`).join(", ") }));
}

type RepairAction = "move" | "skip" | "reopen";
const REPAIRS: Record<RepairAction, string> = { move: "Move to stage", skip: "Skip stage", reopen: "Reopen" };

/** repair a case as an owner (always allowed): move it to a stage, skip one, reopen a closed one. The stages are
 * those of the case's own release (not the draft's), so any case can be repaired, closed or on the active release. */
function RepairSite({ clientId, code, label = "Repair", disabled = false }: { clientId: string; code: string; label?: string; disabled?: boolean }) {
  const queries = useQueryClient();
  const [action, setAction] = useState<RepairAction | null>(null);
  const [stage, setStage] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const path = { client_id: clientId, code };
  const found = useQuery({
    queryKey: ["repair-stages", clientId, code],
    enabled: action !== null,
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/stages", { params: { path } });
      if (!data) throw new Error(error?.detail ?? "Couldn't read this case's stages.");
      return data;
    },
  });
  const stages = (found.data ?? []).map((st) => ({ value: st.key, label: st.name }));
  const preview = useQuery({
    queryKey: ["repair", clientId, code, action, stage],
    enabled: action !== null && stage !== null,
    retry: false,
    queryFn: async () => {
      if (!action || !stage) throw new Error("nothing picked");
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/preview", { params: { path, query: { action, stage } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't check this repair.");
      return data;
    },
  });
  const close = () => {
    setAction(null);
    setStage(null);
    setRefused(undefined);
  };
  async function send(reason: string) {
    if (!action || !stage || sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/owner/clients/{client_id}/cases/{code}/repair", { params: { path }, body: { action, stage, reason } });
      if (!data) {
        const message = error?.detail ?? "Couldn't repair this site.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Repaired", `${code}: ${REPAIRS[action].toLowerCase()} done.`);
      close();
      await queries.invalidateQueries({ queryKey: ["migration", clientId] });
    } finally {
      setSending(false);
    }
  }
  const pick = (a: RepairAction) => {
    setAction(a);
    setStage(null);
  };
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm" aria-label={label === "Repair" ? `Repair ${code}` : label} disabled={disabled}>
            {label}
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Item onClick={() => pick("move")}>{REPAIRS.move}</Menu.Item>
          <Menu.Item onClick={() => pick("skip")}>{REPAIRS.skip}</Menu.Item>
          <Menu.Item onClick={() => pick("reopen")}>{REPAIRS.reopen}</Menu.Item>
        </Menu.Dropdown>
      </Menu>
      <RepairDialog
        opened={action !== null}
        onClose={close}
        title={action ? `${REPAIRS[action]}: ${code}` : "Repair"}
        stages={stages}
        stage={stage}
        onStage={setStage}
        preview={preview.data}
        previewLoading={preview.isFetching}
        error={refused ?? (found.isError ? found.error.message : preview.isError ? preview.error.message : undefined)}
        busy={sending}
        onConfirm={(reason) => void send(reason)}
      />
    </>
  );
}

/** "Reopen stage" for a step a moved site skipped (issue 333), through the repair's preview → confirm. A running site
 * goes back to the stage (`move`); a closed one is reopened at it (`reopen`, which refuses an open case). */
function ReopenStage({ clientId, code, stage, stageName }: { clientId: string; code: string; stage: string; stageName: string }) {
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const path = { client_id: clientId, code };
  const found = useQuery({
    queryKey: ["repair-stages", clientId, code],
    enabled: opened,
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/stages", { params: { path } });
      if (!data) throw new Error(error?.detail ?? "Couldn't read this case's stages.");
      return data;
    },
  });
  const stages = found.data?.length ? found.data.map((st) => ({ value: st.key, label: st.name })) : [{ value: stage, label: stageName }];
  const preview = useQuery({
    queryKey: ["repair-reopen", clientId, code, stage],
    enabled: opened,
    retry: false,
    queryFn: async () => {
      for (const action of ["move", "reopen"] as const) {
        const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/preview", { params: { path, query: { action, stage } } });
        if (data) return { action, preview: data };
        // a closed site can't be moved: reopen it at the stage instead
        if (action === "move" && error?.detail?.startsWith("Only an open case")) continue;
        throw new Error(error?.detail ?? "Couldn't check this repair.");
      }
      throw new Error("Couldn't check this repair.");
    },
  });
  const close = () => {
    setOpened(false);
    setRefused(undefined);
  };
  async function send(reason: string) {
    const action = preview.data?.action;
    if (!action || sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/owner/clients/{client_id}/cases/{code}/repair", { params: { path }, body: { action, stage, reason } });
      if (!data) {
        const message = error?.detail ?? "Couldn't reopen the stage.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Reopened", `${code}: ${stageName} runs again.`);
      close();
      await queries.invalidateQueries({ queryKey: ["migration", clientId] });
    } finally {
      setSending(false);
    }
  }
  return (
    <>
      <Button variant="default" size="compact-sm" aria-label={`Reopen ${stageName} for ${code}`} onClick={() => setOpened(true)}>
        Reopen stage
      </Button>
      <RepairDialog
        opened={opened}
        onClose={close}
        title={`Reopen ${stageName}: ${code}`}
        stages={stages}
        stage={stage}
        onStage={() => undefined}
        preview={preview.data?.preview}
        previewLoading={preview.isFetching}
        error={refused ?? (preview.isError ? preview.error.message : undefined)}
        busy={sending}
        onConfirm={(reason) => void send(reason)}
      />
    </>
  );
}

/** The recent moves' sites that skipped new steps, each stage with "Reopen stage" (issue 333). Nothing reopens on its
 * own. */
function SkippedSteps({ clientId, moves, all }: { clientId: string; moves: MoveOut[]; all: boolean }) {
  const sites = moves
    .filter((m) => m.status !== "running")
    .flatMap((m) =>
      Object.entries(m.skipped ?? {}).map(([code, steps]) => ({
        code,
        to: m.to_version,
        stages: byStage(shownSteps(steps, all)),
        runs: new Set(shownSteps(steps, false).map((s) => s.stage)),
      })),
    )
    .filter((s) => s.stages.length > 0);
  if (sites.length === 0) return null;
  return (
    <Stack gap="xs">
      <Title order={3} size="h4">
        Steps moved sites skipped
      </Title>
      <Text size="sm">
        These sites had passed the place of these new steps before they moved, so the steps don't run for them. Reopening the
        stage runs it again; check what it cancels first.
      </Text>
      <Stack component="ul" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label="Skipped steps">
        {sites.map((site) => (
          <li key={`${site.to}/${site.code}`}>
            <Text size="sm" fw={600}>
              {site.code} (on v{site.to})
            </Text>
            {site.stages.map((g) => (
              <Group key={g.stage} gap="xs" wrap="nowrap">
                <Text size="sm">{g.line}</Text>
                {/* a stage whose steps its rules would skip anyway: reopening it would only cancel work */}
                {site.runs.has(g.stage) && <ReopenStage clientId={clientId} code={site.code} stage={g.stage} stageName={g.stageName} />}
              </Group>
            ))}
          </li>
        ))}
      </Stack>
    </Stack>
  );
}

function FromRelease({ clientId, group, to, busy, all: allSteps }: { clientId: string; group: FromReleaseOut; to: number; busy: boolean; all: boolean }) {
  const queries = useQueryClient();
  const movable = group.cases.filter((c) => c.moves).map((c) => c.code);
  const rechecked = group.cases.filter((c) => (c.rechecks ?? []).length > 0).map((c) => c.code);
  const [picked, setPicked] = useState<string[]>([]);
  const [chose, setChose] = useState<Record<string, { choice: Choice; on: string }>>({});
  // a choice holds only for the decisions it was made on
  const settle: Record<string, Choice> = Object.fromEntries(
    group.cases.flatMap((c) => {
      const made = chose[c.code];
      return made?.on === decisionsOf(to, c) ? [[c.code, made.choice]] : [];
    }),
  );
  const choose = (c: RunningOut, choice: Choice) => setChose((now) => ({ ...now, [c.code]: { choice, on: decisionsOf(to, c) } }));
  const [confirming, setConfirming] = useState(false);
  const [sending, setSending] = useState(false);
  const chosen = picked.filter((code) => movable.includes(code)); // a refetch may have dropped one
  const all = movable.length > 0 && chosen.length === movable.length;
  const unsettled = chosen.filter((code) => rechecked.includes(code) && !settle[code]);

  function toggle(code: string, on: boolean) {
    setPicked((now) => (on ? [...now.filter((c) => c !== code), code] : now.filter((c) => c !== code)));
  }

  async function move() {
    setSending(true);
    try {
      await must(
        api.POST("/owner/clients/{client_id}/migration", {
          params: { path: { client_id: clientId } },
          body: { from_version: group.version, codes: chosen, settle: Object.fromEntries(chosen.flatMap((c) => (settle[c] ? [[c, settle[c]]] : []))) },
        }),
      );
      setConfirming(false);
      setPicked([]);
      setChose({});
      notifyInfo("Moving", `${chosen.length} ${chosen.length === 1 ? "site is" : "sites are"} moving to v${to}.`);
      await queries.invalidateQueries({ queryKey: ["moves", clientId] });
    } catch (e) {
      // nothing moved: the server checks every case again before Operaton runs anything
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't move the sites.");
      await queries.invalidateQueries({ queryKey: ["migration", clientId] });
    } finally {
      setSending(false);
    }
  }

  return (
    <Stack gap="xs">
      <Group justify="space-between">
        <Title order={3} size="h4">
          On v{group.version}
        </Title>
        <Group gap="xs">
          {rechecked.length > 0 && (
            <Button variant="default" disabled={busy} onClick={() => group.cases.filter((c) => rechecked.includes(c.code) && !settle[c.code]).forEach((c) => choose(c, "keep"))}>
              Keep all
            </Button>
          )}
          <Button disabled={busy || chosen.length === 0 || unsettled.length > 0} onClick={() => setConfirming(true)}>
            Move {chosen.length || ""} to v{to}
          </Button>
        </Group>
      </Group>
      {unsettled.length > 0 && <Text size="sm">{`Settle the changed decisions first: ${unsettled.join(", ")}`}</Text>}
      <DataTable<RunningOut>
        caption={`Running sites on v${group.version}`}
        rows={group.cases}
        rowKey={(c) => c.code}
        columns={[
          {
            key: "pick",
            header: "Move",
            render: (c) => (
              <Checkbox
                aria-label={`Move ${c.code}`}
                disabled={!c.moves || busy}
                checked={chosen.includes(c.code)}
                onChange={(e) => toggle(c.code, e.currentTarget.checked)}
              />
            ),
          },
          { key: "repair", header: "Repair", render: (c) => <RepairSite clientId={clientId} code={c.code} /> },
          { key: "code", header: "Site" },
          { key: "stages", header: "Stage", render: (c) => c.stages.join(", ") || "—" },
          { key: "open_steps", header: "Open steps", render: (c) => c.open_steps.join(", ") || "—" },
          {
            key: "moves",
            header: "Impact",
            render: (c) => (
              <Stack gap={2}>
                <StatusPill tone={c.moves ? "done" : "warning"}>{c.moves ? "Moves cleanly" : "Can't move"}</StatusPill>
                {[...c.problems, ...c.notes].map((line) => (
                  <Text key={line} size="xs">
                    {line}
                  </Text>
                ))}
                {shownSteps(c.skipped ?? [], allSteps).length > 0 && (
                  <Text size="xs">{`Skips ${byStage(shownSteps(c.skipped ?? [], allSteps)).map((g) => g.line).join(", ")}: they don't run once it moves`}</Text>
                )}
                {(c.rechecks ?? []).length > 0 && (
                  <Radio.Group
                    label={(c.rechecks ?? []).map(changedLine).join("; ")}
                    aria-label={`Changed decisions of ${c.code}`}
                    value={settle[c.code] ?? null}
                    onChange={(v) => choose(c, v as Choice)}
                  >
                    <Group gap="sm" mt={4}>
                      <Radio value="keep" label="Keep" disabled={busy} />
                      <Radio value="reopen" label="Reopen the stage" disabled={busy || c.keep_only === true} />
                    </Group>
                  </Radio.Group>
                )}
              </Stack>
            ),
          },
        ]}
      />
      {movable.length > 1 && (
        <Checkbox
          label={`All ${movable.length} that move cleanly`}
          checked={all}
          indeterminate={chosen.length > 0 && !all}
          disabled={busy}
          onChange={(e) => setPicked(e.currentTarget.checked ? movable : [])}
        />
      )}

      <Modal opened={confirming} onClose={() => setConfirming(false)} title={`Move ${chosen.length} to v${to}?`}>
        <Stack>
          <Text size="sm">
            {chosen.join(", ")} {chosen.length === 1 ? "continues" : "continue"} on v{to}'s forms, labels and stages from
            the step {chosen.length === 1 ? "it is" : "they are"} on. Open steps keep their assignees. This can't be undone;
            to go back, publish the old configuration again.
          </Text>
          {chosen
            .filter((c) => settle[c] === "reopen")
            .map((c) => (
              <Text key={c} size="sm">
                {`${c}: once it moved, the first stage with a changed decision starts again from its first step. If that stage is running, only it restarts and its open steps are cancelled; if not, the stages running now are cancelled with their open steps, and the stages after it run again.`}
              </Text>
            ))}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button loading={sending} onClick={() => void move()}>
              Move
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

/** Any case by its code: closed ones and ones on the active release are not in the older-release table below. */
function RepairByCode({ clientId }: { clientId: string }) {
  const [code, setCode] = useState("");
  const shown = code.trim();
  return (
    <Group align="flex-end" gap="xs">
      <TextInput label="Case code" placeholder="MX-0001" value={code} onChange={(e) => setCode(e.currentTarget.value)} />
      <RepairSite key={shown} clientId={clientId} code={shown} label="Repair a case by code" disabled={shown === ""} />
    </Group>
  );
}

/** A move's "Reopen the stage" the worker hasn't run yet (#367). */
const reopening = (m: MoveOut): boolean => Object.values(m.rechecks ?? {}).some((s) => s.choice === "reopen" && s.outcome == null);

export function RunningSites({ clientId }: { clientId: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const moves = useQuery({
    queryKey: ["moves", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/migration/moves", path)),
    // a running move is polled; the read that sees it finished records the cases it moved. Then
    // the worker reopens the stages chosen for it (#367), so those are polled until it has
    refetchInterval: (q) => (q.state.data?.some((m) => m.status === "running") ? 3000 : q.state.data?.some(reopening) ? 5000 : false),
  });
  const running = moves.data?.some((m) => m.status === "running") ?? false;
  const [wasRunning, setWasRunning] = useState(false);
  if (running !== wasRunning) {
    setWasRunning(running);
    if (!running) void queries.invalidateQueries({ queryKey: ["migration", clientId] }); // it finished
  }
  // a case whose reopen was pending couldn't move: once the worker ran them all, the impact says so no more
  const pending = moves.data?.some(reopening) ?? false;
  const [wasPending, setWasPending] = useState(false);
  if (pending !== wasPending) {
    setWasPending(pending);
    if (!pending) void queries.invalidateQueries({ queryKey: ["migration", clientId] });
  }
  const impact = useQuery({
    queryKey: ["migration", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/migration", path)),
  });
  const latest = moves.data?.[0];
  const [allSkipped, setAllSkipped] = useState(false);
  const byRule = [...(moves.data ?? []).flatMap((m) => Object.values(m.skipped ?? {}).flat()), ...(impact.data?.releases ?? []).flatMap((g) => g.cases.flatMap((c) => c.skipped ?? []))].some((s) => s.would_run === false);
  const settled = Object.entries(latest?.rechecks ?? {});

  return (
    <Stack gap="sm">
      <Group justify="space-between">
        <Title order={2} size="h3">
          Running sites
        </Title>
        <Button variant="default" loading={impact.isFetching} onClick={() => void impact.refetch()}>
          Check again
        </Button>
      </Group>
      <Text size="sm">
        Running sites finish on the release they started on, unless the release was published with "Move running sites".
        Sites that move continue on the active release; the check below says, per site, whether its stage and open steps
        are still in it.
      </Text>
      <RepairByCode clientId={clientId} />
      {latest &&
        (latest.status === "failed" ? (
          <Notice tone="error" title="Last move stopped">
            <Text size="sm">{moveLine(latest)}</Text>
            {startedBy(latest) && <Text size="sm">{startedBy(latest)}</Text>}
          </Notice>
        ) : (
          <Group gap="xs" role="status">
            <StatusPill tone={latest.status === "running" ? "open" : "done"}>{latest.status === "running" ? "Moving" : "Moved"}</StatusPill>
            <Text size="sm">{moveLine(latest)}</Text>
            {startedBy(latest) && (
              <Text size="sm" c="dimmed">
                {startedBy(latest)}
              </Text>
            )}
          </Group>
        ))}
      {latest && settled.length > 0 && (
        <Stack component="ul" gap={2} m={0} p={0} style={{ listStyle: "none" }} aria-label="Changed decisions settled">
          {settled.map(([code, s]) => (
            <Text component="li" key={code} size="sm">
              {`${code}: ${s.choice === "keep" ? `kept (${s.rechecks.map(changedLine).join("; ")})` : (s.outcome ?? `${s.stage_name} starts again once it moved (within a minute)`)}`}
            </Text>
          ))}
        </Stack>
      )}
      {byRule && <Switch label="Show steps skipped by their rule" checked={allSkipped} onChange={(e) => setAllSkipped(e.currentTarget.checked)} />}
      {moves.data && <SkippedSteps clientId={clientId} moves={moves.data} all={allSkipped} />}
      {impact.isError && (
        <Notice tone="error" title="Couldn't check the running sites">
          <Text size="sm">{impact.error.message}</Text>
        </Notice>
      )}
      {impact.data &&
        (impact.data.releases.length === 0 || impact.data.to_version === null ? (
          <Text size="sm">Every running site is on the active release.</Text>
        ) : (
          <Stack component="ul" gap="lg" m={0} p={0} style={{ listStyle: "none" }}>
            {impact.data.releases.map((group) => (
              <li key={group.version}>
                <FromRelease clientId={clientId} group={group} to={impact.data.to_version ?? 0} busy={running} all={allSkipped} />
              </li>
            ))}
          </Stack>
        ))}
    </Stack>
  );
}
