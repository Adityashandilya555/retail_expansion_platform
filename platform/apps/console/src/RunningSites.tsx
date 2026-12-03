// Running sites on older releases (#66, blueprint §11): the impact screen, then the owner's confirmed move to the
// active release. Nothing moves until the owner confirms; Operaton runs the move in batches, and this polls the move
// until it finished (reading it records the cases that moved).
import { Button, Checkbox, Group, List, Modal, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError, notifyInfo, StatusPill } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type RunningOut = components["schemas"]["RunningOut"];
type FromReleaseOut = components["schemas"]["FromReleaseOut"];
type MoveOut = components["schemas"]["MoveOut"];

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

function FromRelease({ clientId, group, to, busy }: { clientId: string; group: FromReleaseOut; to: number; busy: boolean }) {
  const queries = useQueryClient();
  const movable = group.cases.filter((c) => c.moves).map((c) => c.code);
  const [picked, setPicked] = useState<string[]>([]);
  const [confirming, setConfirming] = useState(false);
  const [sending, setSending] = useState(false);
  const chosen = picked.filter((code) => movable.includes(code)); // a refetch may have dropped one
  const all = movable.length > 0 && chosen.length === movable.length;

  function toggle(code: string, on: boolean) {
    setPicked((now) => (on ? [...now.filter((c) => c !== code), code] : now.filter((c) => c !== code)));
  }

  async function move() {
    setSending(true);
    try {
      await must(
        api.POST("/owner/clients/{client_id}/migration", {
          params: { path: { client_id: clientId } },
          body: { from_version: group.version, codes: chosen },
        }),
      );
      setConfirming(false);
      setPicked([]);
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
        <Button disabled={busy || chosen.length === 0} onClick={() => setConfirming(true)}>
          Move {chosen.length || ""} to v{to}
        </Button>
      </Group>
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

export function RunningSites({ clientId }: { clientId: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const moves = useQuery({
    queryKey: ["moves", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/migration/moves", path)),
    // a running move is polled; the read that sees it finished records the cases it moved
    refetchInterval: (q) => (q.state.data?.some((m) => m.status === "running") ? 3000 : false),
  });
  const running = moves.data?.some((m) => m.status === "running") ?? false;
  const [wasRunning, setWasRunning] = useState(false);
  if (running !== wasRunning) {
    setWasRunning(running);
    if (!running) void queries.invalidateQueries({ queryKey: ["migration", clientId] }); // it finished
  }
  const impact = useQuery({
    queryKey: ["migration", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/migration", path)),
  });
  const latest = moves.data?.[0];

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
        Running sites finish on the release they started on. Sites that move continue on the active release; the check below
        says, per site, whether its stage and open steps are still in it.
      </Text>
      {latest &&
        (latest.status === "failed" ? (
          <Notice tone="error" title="Last move stopped">
            <Text size="sm">{moveLine(latest)}</Text>
          </Notice>
        ) : (
          <Group gap="xs" role="status">
            <StatusPill tone={latest.status === "running" ? "open" : "done"}>{latest.status === "running" ? "Moving" : "Moved"}</StatusPill>
            <Text size="sm">{moveLine(latest)}</Text>
          </Group>
        ))}
      {impact.isError && (
        <Notice tone="error" title="Couldn't check the running sites">
          <Text size="sm">{impact.error.message}</Text>
        </Notice>
      )}
      {impact.data &&
        (impact.data.releases.length === 0 || impact.data.to_version === null ? (
          <Text size="sm">Every running site is on the active release.</Text>
        ) : (
          <List listStyleType="none" spacing="lg">
            {impact.data.releases.map((group) => (
              <List.Item key={group.version}>
                <FromRelease clientId={clientId} group={group} to={impact.data.to_version ?? 0} busy={running} />
              </List.Item>
            ))}
          </List>
        ))}
    </Stack>
  );
}
