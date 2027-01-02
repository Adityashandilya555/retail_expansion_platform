// Running sites on older releases (#66, blueprint §11). One release change moves them to the active release (issue
// 434, ReleaseChange.tsx): the owner's, the client admin's, or a publish with "Move running sites". Below it, the moves
// so far, polled while one runs (reading it records the cases that moved), each saying who started it. A moved site
// never runs the new steps before the point it was at; they are listed per site with a "Reopen stage" repair, those its
// own rule would skip anyway only on request (#367). A changed rule a site passed (issue 366) is settled by the release
// change's choice: keep what was decided, or redo the stage once it moved.
import { Button, Group, Stack, Switch, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, notifyError, notifyInfo, RepairDialog, StatusPill } from "@zm/ui";
import { useState } from "react";
import { CHANGED, ReleaseChange } from "./ReleaseChange";
import { CloseSite } from "./CloseSite";
import { invalidateSites, RepairSite } from "./RepairSite";
import { api, must } from "./session";
import { CASES, cap, useCaseNouns, type CaseNouns } from "./nouns";

type MoveOut = components["schemas"]["MoveOut"];
type SkippedStepOut = components["schemas"]["SkippedStepOut"];
type RecheckOut = components["schemas"]["RecheckOut"];

/** A changed rule a site passed (issue 366), as the owner reads it. */
export function changedLine(r: RecheckOut): string {
  return `${CHANGED[r.kind]}: was ${r.was}, now ${r.now}`;
}

/** The skipped steps shown: by default only those that would run for the site (#367). */
export function shownSteps(steps: SkippedStepOut[], all: boolean): SkippedStepOut[] {
  return all ? steps : steps.filter((s) => s.would_run !== false); // an older API sends none: it runs
}

/** One line for a move, as the owner reads it. */
export function moveLine(m: MoveOut, nouns: CaseNouns = CASES): string {
  const what = `v${m.from_version} → v${m.to_version}, ${m.cases} ${m.cases === 1 ? nouns.one : nouns.many}`;
  if (m.status === "running") {
    const total = m.batches.reduce((n, b) => n + b.total, 0);
    const done = m.batches.reduce((n, b) => n + b.completed, 0);
    return `Moving ${what}: ${done} of ${total} steps done`;
  }
  if (m.status === "failed") return `Move ${what} stopped: ${m.moved ?? 0} moved; Operaton kept the jobs it couldn't run`;
  return `Moved ${what}: ${m.moved ?? 0} on v${m.to_version} now`;
}

const CHANGE_BY: Record<NonNullable<MoveOut["change_by"]>, string> = { owner: "owner", admin: "client admin", publish: "publish" };

/** Who started a move: a release change's (issue 434) by who opened it; none for the owner's own move; the worker's
 * move on publish from before release changes (issue 333) says so. */
export function startedBy(m: MoveOut): string | null {
  if (m.change_by) return `Release change by ${CHANGE_BY[m.change_by]}`;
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
      await invalidateSites(queries, clientId);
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
  const nouns = useCaseNouns(clientId);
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
        {`Steps moved ${nouns.many} skipped`}
      </Title>
      <Text size="sm">
        {`These ${nouns.many} had passed the place of these new steps before they moved, so the steps don't run for them. `}
        Reopening the stage runs it again; check what it cancels first.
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

/** Any case by its code: closed ones and ones on the active release are not in the older-release table below. */
function RepairByCode({ clientId }: { clientId: string }) {
  const [code, setCode] = useState("");
  const shown = code.trim();
  return (
    <Group align="flex-end" gap="xs">
      <TextInput label="Case code" placeholder="MX-0001" value={code} onChange={(e) => setCode(e.currentTarget.value)} />
      <RepairSite key={shown} clientId={clientId} code={shown} label="Repair a case by code" disabled={shown === ""} />
      {/* issue 526: whatever the flow offers, an owner can end it */}
      <CloseSite key={`close ${shown}`} clientId={clientId} code={shown} disabled={shown === ""} />
    </Group>
  );
}

/** A move's "Reopen the stage" the worker hasn't run yet (#367). */
const reopening = (m: MoveOut): boolean => Object.values(m.rechecks ?? {}).some((s) => s.choice === "reopen" && s.outcome == null);

/** What was done with a moved site's changed decisions. */
function settledLine(s: NonNullable<MoveOut["rechecks"]>[string]): string {
  if (s.choice === "keep") return `kept (${s.rechecks.map(changedLine).join("; ")})`;
  if (s.choice === "ask") return "moved, and what it missed is asked for";
  return s.outcome ?? `${s.stage_name} starts again once it moved (within a minute)`;
}

function MoveItem({ move, nouns }: { move: MoveOut; nouns: CaseNouns }) {
  const settled = Object.entries(move.rechecks ?? {});
  const by = startedBy(move);
  return (
    <li>
      {move.status === "failed" ? (
        <Notice tone="error" title="Move stopped">
          <Text size="sm">{moveLine(move, nouns)}</Text>
          {by && <Text size="sm">{by}</Text>}
        </Notice>
      ) : (
        <Group gap="xs">
          <StatusPill tone={move.status === "running" ? "open" : "done"}>{move.status === "running" ? "Moving" : "Moved"}</StatusPill>
          <Text size="sm">{moveLine(move, nouns)}</Text>
          {by && (
            <Text size="sm" c="dimmed">
              {by}
            </Text>
          )}
        </Group>
      )}
      {settled.length > 0 && (
        <Stack component="ul" gap={2} m={0} pl="md" aria-label="Changed decisions settled">
          {settled.map(([code, s]) => (
            <Text component="li" key={code} size="sm">
              {`${code}: ${settledLine(s)}`}
            </Text>
          ))}
        </Stack>
      )}
    </li>
  );
}

export function RunningSites({ clientId }: { clientId: string }) {
  const queries = useQueryClient();
  const nouns = useCaseNouns(clientId);
  const moves = useQuery({
    queryKey: ["moves", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/migration/moves", { params: { path: { client_id: clientId } } })),
    // a running move is polled; the read that sees it finished records the cases it moved. Then
    // the worker reopens the stages chosen for it (#367), so those are polled until it has
    refetchInterval: (q) => (q.state.data?.some((m) => m.status === "running") ? 3000 : q.state.data?.some(reopening) ? 5000 : false),
  });
  // a move finished, or the worker ran its pending reopens: the sites' outcomes changed, so they are sorted again
  const busy = (moves.data?.some((m) => m.status === "running") ?? false) || (moves.data?.some(reopening) ?? false);
  const [wasBusy, setWasBusy] = useState(false);
  if (busy !== wasBusy) {
    setWasBusy(busy);
    if (!busy) void invalidateSites(queries, clientId);
  }
  const [allSkipped, setAllSkipped] = useState(false);
  const byRule = (moves.data ?? []).flatMap((m) => Object.values(m.skipped ?? {}).flat()).some((s) => s.would_run === false);

  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        {`Running ${nouns.many}`}
      </Title>
      <Text size="sm">
        {`Running ${nouns.many} finish on the release they started on until a release change moves them. ${cap(nouns.many)} that `}
        move continue on the active release from the step they are on.
      </Text>
      <ReleaseChange clientId={clientId} />
      <RepairByCode clientId={clientId} />
      {moves.data && moves.data.length > 0 && (
        <Stack gap="xs">
          <Title order={3} size="h4">
            Moves
          </Title>
          <Stack component="ul" gap="xs" m={0} p={0} style={{ listStyle: "none" }} aria-label="Moves">
            {moves.data.map((m) => (
              <MoveItem key={m.id} move={m} nouns={nouns} />
            ))}
          </Stack>
          {byRule && <Switch label="Show steps skipped by their rule" checked={allSkipped} onChange={(e) => setAllSkipped(e.currentTarget.checked)} />}
          <SkippedSteps clientId={clientId} moves={moves.data} all={allSkipped} />
        </Stack>
      )}
    </Stack>
  );
}
