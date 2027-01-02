// The Publish dialog (#43, S2-09): what changes against the live release, the owner's migration decisions (#66),
// what must be fixed first, then the confirm. Publishing itself is S1-08b's endpoint; it checks the draft again, so
// a check that couldn't run here doesn't block it. Who the draft's org moves take where is listed before Publish (#332).
// A change request with edits in the draft is approved, or its edits taken out, before Publish (issue 700).
// "Move running sites to this release" (issue 333, checked by default) has the worker move the running sites that move
// cleanly once the release is live; the rest stay on their release, listed under Running sites.
// The build phases' checks (issue 539) that stop this Publish are listed with their Pass; a check that couldn't load
// doesn't block. When the sandbox engine can't check a live client's release (issue 531), Publish is refused and the dialog asks why
// it should go on; the reason is for that one Publish and shows in the Releases table.
import { Anchor, Button, Checkbox, Group, List, Modal, Radio, Stack, Text, TextInput } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, notifyError, notifyInfo } from "@zm/ui";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { ENGINE, Reason, StepChecks, useChecks } from "./Checks";
import { DroppedFlows } from "./DroppedFlows";
import { api, must } from "./session";
import { CASES, cap, nounsOf, useCaseNouns, type CaseNouns } from "./nouns";

type DraftDiff = components["schemas"]["DraftDiff"];
type FieldDecisionOut = components["schemas"]["FieldDecisionOut"];
type Choice = NonNullable<FieldDecisionOut["choice"]>;
type EngineMessage = components["schemas"]["EngineMessage"];
type MovesOut = components["schemas"]["OrgMovesOut"];
type UniqueGroups = components["schemas"]["UniqueGroupsOut"];
type DraftRequests = components["schemas"]["DraftRequests"];
type ClientOverview = components["schemas"]["ClientOverview"];

/** What a publish would change, as the API words it (issue 538): a short list per group with a change. */
export function Changes({ diff, label }: { diff: DraftDiff; label: string }) {
  return (
    <Stack gap="xs" role="group" aria-label={label}>
      {diff.groups.map((group) => (
        <Stack gap={4} key={group.key}>
          <Text size="sm" fw={500}>
            {group.title}
          </Text>
          <List size="sm" aria-label={group.title}>
            {group.lines.map((line, i) => (
              <List.Item key={i}>{line}</List.Item>
            ))}
          </List>
        </Stack>
      ))}
    </Stack>
  );
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The client's running cases, from the dashboard's overview (issue 333); null when it doesn't know. */
export function runningSites(overview: ClientOverview[] | undefined, clientId: string): number | null {
  const flows = (Array.isArray(overview) ? overview : []).find((c) => c.id === clientId)?.cases_in_progress;
  return flows ? flows.reduce((n, f) => n + f.count, 0) : null;
}

/** The note under "Move running sites to this release": the exact result is the move itself (plans need the release). */
export function moveNote(running: number | null, nouns: CaseNouns = CASES): string {
  const rest = `any that can't move stay on their release and are listed under Running ${nouns.many}`;
  return running === null
    ? `Running ${nouns.many} that move cleanly follow it; ${rest}.`
    : `${count(running, `running ${nouns.one}`, `running ${nouns.many}`)}; ${rest}.`;
}

/** One line per level the draft's org moves take somewhere (#332): who moves now and the open tasks that follow. */
export function moveLines(found: MovesOut): string[] {
  return found.moves.map((m) => {
    const who = m.people ? count(m.people, "person", "people") : "Nobody now";
    const tasks = m.tasks ? `; ${count(m.tasks, "open task follows", "open tasks follow")} them` : "";
    return `${who}: ${m.from.name} → ${m.to.name}${tasks}`;
  });
}

/** The owner's decisions the draft asks for (#66): a type change to confirm, and who a newly required field binds. */
function Decisions({ clientId, decisions, next }: { clientId: string; decisions: FieldDecisionOut[]; next: number }) {
  const queries = useQueryClient();
  const nouns = useCaseNouns(clientId);
  const [saving, setSaving] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  async function decide(d: FieldDecisionOut, choice: Choice) {
    setSaving(`${d.field}/${d.kind}`);
    setFailed(null);
    try {
      await must(
        api.PUT("/owner/clients/{client_id}/draft/decisions/{field}/{kind}", {
          params: { path: { client_id: clientId, field: d.field, kind: d.kind } },
          body: { choice },
        }),
      );
      await Promise.all(["decisions", "validate", "checks"].map((key) => queries.invalidateQueries({ queryKey: [key, clientId] })));
    } catch (e) {
      setFailed(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't save the decision.");
    } finally {
      setSaving(null);
    }
  }

  return (
    <Stack gap="sm" role="group" aria-label="Migration decisions">
      <Text size="sm" fw={600}>
        Decide before publishing
      </Text>
      {decisions.map((d) =>
        d.kind === "type" ? (
          <Checkbox
            key={`${d.field}/type`}
            label={`Change ${d.label} from ${d.was} to ${d.now}`}
            description="Stored values are kept as they were entered."
            checked={d.choice === "keep_values"}
            disabled={saving !== null || d.choice === "keep_values"}
            onChange={(e) => e.currentTarget.checked && void decide(d, "keep_values")}
          />
        ) : (
          <Radio.Group
            key={`${d.field}/required`}
            label={`${d.label} becomes required`}
            description={`${cap(nouns.many)} started before v${next} that move to it later are asked for it only if it binds them too.`}
            value={d.choice ?? d.default ?? "new_cases"}
            onChange={(v) => void decide(d, v as Choice)}
          >
            <Group mt="xs">
              <Radio value="new_cases" label={`New ${nouns.many} only`} disabled={saving !== null} />
              <Radio value="running_cases" label={`Running ${nouns.many} too`} disabled={saving !== null} />
            </Group>
          </Radio.Group>
        ),
      )}
      {failed && (
        <Notice tone="error" title="Not saved">
          <Text size="sm">{failed}</Text>
        </Notice>
      )}
    </Stack>
  );
}

/** Cases that already share a value a unique rule of the draft forbids (issue 481): publish waits until the owner keeps
 * them, rule by rule, or their values are corrected. */
function Clashes({ clientId, rules }: { clientId: string; rules: UniqueGroups[] }) {
  const queries = useQueryClient();
  const nouns = useCaseNouns(clientId);
  const [saving, setSaving] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  async function keep(r: UniqueGroups) {
    setSaving(r.rule);
    setFailed(null);
    try {
      await must(
        api.PUT("/owner/clients/{client_id}/draft/unique-clashes/{rule}", {
          params: { path: { client_id: clientId, rule: r.rule } },
          body: { groups: r.groups },
        }),
      );
    } catch (e) {
      setFailed(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't save the decision.");
    } finally {
      // after a refusal too: the clashes changed, so show them as they are now
      await Promise.all(["unique-clashes", "validate", "checks"].map((key) => queries.invalidateQueries({ queryKey: [key, clientId] })));
      setSaving(null);
    }
  }

  return (
    <Stack gap="sm" role="group" aria-label="Values already shared">
      <Text size="sm" fw={600}>
        {cap(nouns.many)} that already share a value
      </Text>
      {rules.map((r) => (
        <Stack key={r.rule} gap={4}>
          <List size="sm" aria-label={`${cap(nouns.many)} with the same ${r.label}`}>
            {r.groups.slice(0, SHOWN).map((codes) => (
              <List.Item key={codes.join()}>{`${r.label}: ${codes.join(", ")}`}</List.Item>
            ))}
            {r.groups.length > SHOWN && <List.Item>{`and ${r.groups.length - SHOWN} more`}</List.Item>}
          </List>
          <Checkbox
            label={`Keep these, and allow no more with the same ${r.label}`}
            description={`Or correct the values on the ${nouns.many} first; this list then empties.`}
            checked={r.decided}
            disabled={saving !== null || r.decided}
            onChange={(e) => e.currentTarget.checked && void keep(r)}
          />
        </Stack>
      ))}
      {failed && (
        <Notice tone="error" title="Not saved">
          <Text size="sm">{failed}</Text>
        </Notice>
      )}
    </Stack>
  );
}

/** Change requests nobody has decided whose edits are in the draft (issue 700): each is approved, or its edits taken
 * out, before Publish. Those rejected before that rule are named, and don't stop it. */
function Requests({ clientId, found }: { clientId: string; found: DraftRequests }) {
  const queries = useQueryClient();
  const [saving, setSaving] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  async function answer(id: string, how: "approve" | "take-out") {
    setSaving(id);
    setFailed(null);
    try {
      const path = { params: { path: { change_request_id: id } } };
      await must(how === "approve" ? api.POST("/owner/change-requests/{change_request_id}/approve", path) : api.POST("/owner/change-requests/{change_request_id}/take-out", path));
    } catch (e) {
      setFailed(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't save that. Try again.");
    } finally {
      // the draft is another one without the edits: everything here is read again
      await Promise.all(["draft-requests", "draft", "changes", "validate", "diff", "decisions", "unique-clashes", "dropped-flows", "org-moves", "checks"].map((key) => queries.invalidateQueries({ queryKey: [key, clientId] })));
      void queries.invalidateQueries({ queryKey: ["change-requests"] });
      void queries.invalidateQueries({ queryKey: ["review", id] });
      setSaving(null);
    }
  }

  const row = (r: DraftRequests["open"][number], approve: boolean) => (
    <List.Item key={r.id}>
      <Stack gap={4}>
        <Anchor component={Link} to={`/change-requests/${r.id}`} size="sm" c="inherit" underline="always">
          {r.summary}
        </Anchor>
        <Group gap="xs">
          {approve && (
            <Button size="compact-sm" variant="default" loading={saving === r.id} disabled={saving !== null} onClick={() => void answer(r.id, "approve")} aria-label={`Approve: ${r.summary}`}>
              Approve
            </Button>
          )}
          <Button size="compact-sm" variant="default" loading={saving === r.id} disabled={saving !== null} onClick={() => void answer(r.id, "take-out")} aria-label={`Take ${count(r.edits, "edit", "edits")} out: ${r.summary}`}>
            {`Take ${count(r.edits, "edit", "edits")} out`}
          </Button>
        </Group>
      </Stack>
    </List.Item>
  );
  return (
    <>
      {found.open.length > 0 && (
        <Notice tone="error" title="Change requests to decide first">
          <Text size="sm">Their edits are in the draft, and nobody has approved them.</Text>
          <List size="sm" mt="xs" spacing="sm" aria-label="Change requests to decide first">
            {found.open.map((r) => row(r, r.status !== "rejected"))}
          </List>
        </Notice>
      )}
      {found.rejected.length > 0 && (
        <Notice tone="warning" title="Rejected, but still in the draft">
          <Text size="sm">Publish keeps these edits, and the client admin will read that part of the request was used.</Text>
          <List size="sm" mt="xs" spacing="sm" aria-label="Rejected, but still in the draft">
            {found.rejected.map((r) => row(r, false))}
          </List>
        </Notice>
      )}
      {failed && (
        <Notice tone="error" title="Not saved">
          <Text size="sm">{failed}</Text>
        </Notice>
      )}
    </>
  );
}

const SHOWN = 10;

export function PublishDialog({
  clientId,
  clientName,
  next,
  opened,
  onClose,
}: {
  clientId: string;
  clientName: string;
  /** The version this publish would create; the live one is `next - 1` (none before v1). */
  next: number;
  opened: boolean;
  onClose: () => void;
}) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  // the dock shares "validate" and refreshes it after each change, so this stays current
  const problems = useQuery({
    queryKey: ["validate", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/validate", path)),
    enabled: opened,
  });
  const diff = useQuery({
    queryKey: ["diff", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/diff", path)),
    enabled: opened,
  });
  const decisions = useQuery({
    queryKey: ["decisions", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/decisions", path)),
    enabled: opened,
  });
  const clashes = useQuery({
    queryKey: ["unique-clashes", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/unique-clashes", path)),
    enabled: opened,
  });
  const dropped = useQuery({
    queryKey: ["dropped-flows", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/dropped-flows", path)),
    enabled: opened,
    // closed cases stay open until their clean-up steps end, which nothing here is told of
    refetchInterval: (q) => (q.state.data?.flows.some((f) => f.cases.some((c) => c.closing)) ? 5000 : false),
  });
  // fewer than before: the draft's problems named the ones that are gone
  const openCases = dropped.data?.flows.reduce((n, f) => n + f.cases.length, 0);
  const openBefore = useRef(openCases);
  useEffect(() => {
    if ((openCases ?? 0) < (openBefore.current ?? 0))
      for (const key of ["validate", "checks", "migration"]) void queries.invalidateQueries({ queryKey: [key, clientId] });
    openBefore.current = openCases;
  }, [openCases, clientId, queries]);
  const checks = useChecks(clientId, "publish", opened);
  const requests = useQuery({
    queryKey: ["draft-requests", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/requests", path)),
    enabled: opened,
  });
  const moves = useQuery({
    queryKey: ["org-moves", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/moves", path)),
    enabled: opened,
  });
  // the dashboard's numbers (cached there): how many sites run now, on any release
  const overview = useQuery({
    queryKey: ["clients", "overview"],
    queryFn: () => must(api.GET("/owner/clients/overview")),
    enabled: opened,
  });
  const nouns = nounsOf(overview.data, clientId);
  const [moveRunning, setMoveRunning] = useState(true);
  const moved = moves.data ? moveLines(moves.data) : [];
  const stuck = moves.data?.problems ?? [];
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  // why the client's engine refused the release (#213): owner-only, never shown in the client app
  const [engine, setEngine] = useState<EngineMessage[]>([]);
  // the sandbox engine couldn't check the release (issue 531): the owner may say why to publish anyway
  const [unchecked, setUnchecked] = useState(false);
  const [reason, setReason] = useState("");
  // what the draft's own errors stop is listed with them, under "Fix these first"
  const found = (checks.data?.checks ?? []).filter((c) => !c.stops || c.passable || c.rule === ENGINE);
  const engineOut = found.find((c) => c.rule === ENGINE && c.stops);
  const askEngine = unchecked || engineOut !== undefined;
  // roles a flow uses that nobody holds: the publish went through, so the dialog stays open to say so
  const [warnings, setWarnings] = useState<string[]>([]);
  const [published, setPublished] = useState<{ version: number; created: boolean } | null>(null);
  const live = next - 1;
  // a check that failed doesn't block: publishing checks the draft again; a cached one waits for its
  // refetch, so the summary on screen is the one that gets published
  const blocked =
    problems.isFetching || diff.isFetching || decisions.isFetching || clashes.isFetching || moves.isFetching || dropped.isFetching || checks.isFetching || requests.isFetching || (requests.data?.open.length ?? 0) > 0 || found.some((c) => c.stops && c.passable) || (problems.data?.length ?? 0) > 0 || stuck.length > 0 || (dropped.data?.flows.length ?? 0) > 0;
  // a type change waiting for the owner is asked for above, not listed again as a problem
  const asked = new Set((decisions.data ?? []).filter((d) => d.kind === "type").map((d) => `fields.${d.field}.type`));
  for (const c of clashes.data ?? []) asked.add(`unique.${c.rule}`);
  const listed = (problems.data ?? []).filter((p) => !asked.has(p.path));

  function close() {
    setMoveRunning(true);
    setFailed(null);
    setEngine([]);
    setUnchecked(false);
    setReason("");
    setWarnings([]);
    setPublished(null);
    onClose();
  }

  async function publish() {
    setBusy(true);
    setFailed(null);
    setEngine([]);
    try {
      const why = askEngine && reason.trim();
      const body = { move_running: live > 0 && moveRunning, ...(why ? { without_sandbox: why } : {}) };
      const { data: done, error } = await api.POST("/owner/clients/{client_id}/publish", { ...path, body });
      if (done === undefined) {
        setEngine(error?.engine ?? []);
        setUnchecked(error?.code === "no_engine_check");
        // the draft changed since the dialog looked (an agent's edit): show what stops it now
        if (error?.code === "open_requests") await queries.invalidateQueries({ queryKey: ["draft-requests", clientId] });
        if (error?.code === "checks") await queries.invalidateQueries({ queryKey: ["checks", clientId] });
        throw new Error(error?.detail ?? "Request failed");
      }
      await Promise.all(
        ["client", "diff", "draft", "decisions", "unique-clashes", "dropped-flows", "migration", "moves", "org-moves", "checks", "draft-requests"].map((key) => queries.invalidateQueries({ queryKey: [key, clientId] })),
      );
      const people = done.moved?.people ? ` ${count(done.moved.people, "person", "people")} moved with the org changes.` : "";
      if (done.created) notifyInfo("Published", `Release v${done.version} is live.${people}`);
      else notifyInfo("No new release", `v${done.version} stays live.`);
      if (done.warnings?.length) {
        setPublished({ version: done.version, created: done.created });
        setWarnings(done.warnings);
      }
      else close();
    } catch (e) {
      // the dialog stays open with the reason; the active release is unchanged (S1-08b writes nothing on failure)
      setFailed(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't publish.");
    } finally {
      setBusy(false);
    }
  }

  if (warnings.length > 0)
    return (
      <Modal opened={opened} onClose={close} title={published?.created === false ? "No new release" : `Published v${published?.version ?? next}`}>
        <Stack>
          <Notice tone="warning" title={published?.created === false ? `v${published.version} stays live` : "Published, with warnings"}>
            <List size="sm" aria-label="Publish warnings">
              {warnings.map((w) => (
                <List.Item key={w}>{w}</List.Item>
              ))}
            </List>
          </Notice>
          <Group justify="flex-end">
            <Button onClick={close}>Done</Button>
          </Group>
        </Stack>
      </Modal>
    );

  return (
    <Modal opened={opened} onClose={close} title={`Publish v${next}?`}>
      <Stack>
        <Text size="sm">The draft is compiled and deployed to {clientName}'s own Operaton as release v{next}.</Text>
        {live > 0 ? (
          <Checkbox
            label={`Move running ${nouns.many} to this release`}
            description={moveNote(runningSites(overview.data, clientId), nouns)}
            checked={moveRunning}
            onChange={(e) => setMoveRunning(e.currentTarget.checked)}
          />
        ) : null}
        <Text size="sm">
          {`New ${nouns.many} start on v${next}.`}{" "}
          {live > 0 && !moveRunning
            ? `Running ${nouns.many} stay on their release; they can be moved to it afterwards, under Running ${nouns.many}.`
            : null}
        </Text>

        {diff.isError && (
          <Notice tone="warning" title="Couldn't load the changes">
            <Text size="sm">{diff.error.message}</Text>
          </Notice>
        )}
        {diff.data &&
          (diff.data.groups.length ? (
            <Changes diff={diff.data} label={live ? `Changes since v${live}` : "What v1 holds"} />
          ) : (
            <Text size="sm">{live ? `No changes since v${live}.` : "The draft is empty."}</Text>
          ))}

        {moved.length > 0 && (
          <Stack gap={4}>
            <Text size="sm" fw={500}>
              People who move on Publish
            </Text>
            <List size="sm" aria-label="People who move on Publish">
              {moved.map((line) => (
                <List.Item key={line}>{line}</List.Item>
              ))}
            </List>
          </Stack>
        )}
        {stuck.length > 0 && (
          <Notice tone="error" title="These org moves can't be applied">
            <List size="sm" aria-label="Org moves that can't be applied">
              {stuck.map((line) => (
                <List.Item key={line}>{line}</List.Item>
              ))}
            </List>
          </Notice>
        )}
        {moves.isError && (
          <Notice tone="warning" title="Couldn't load who moves">
            <Text size="sm">Publishing checks the org moves again.</Text>
          </Notice>
        )}

        {requests.data && <Requests clientId={clientId} found={requests.data} />}
        {requests.isError && (
          <Notice tone="warning" title="Couldn't check for change requests">
            <Text size="sm">Publishing checks them again.</Text>
          </Notice>
        )}

        {problems.isError && (
          <Notice tone="warning" title="Couldn't check the draft">
            <Text size="sm">Publishing checks it again.</Text>
          </Notice>
        )}
        {decisions.data && decisions.data.length > 0 && <Decisions clientId={clientId} decisions={decisions.data} next={next} />}
        {clashes.data && clashes.data.length > 0 && <Clashes clientId={clientId} rules={clashes.data} />}
        {dropped.data && dropped.data.flows.length > 0 && <DroppedFlows clientId={clientId} found={dropped.data} />}
        {dropped.isError && (
          <Notice tone="warning" title="Couldn't check for open cases of dropped flows">
            <Text size="sm">Publishing checks them again.</Text>
          </Notice>
        )}
        {clashes.isError && (
          <Notice tone="warning" title="Couldn't check for shared values">
            <Text size="sm">Publishing checks them again.</Text>
          </Notice>
        )}
        {decisions.isError && (
          <Notice tone="warning" title="Couldn't load the decisions">
            <Text size="sm">Publishing checks them again.</Text>
          </Notice>
        )}

        {listed.length > 0 && (
          <Notice tone="error" title="Fix these first">
            <List size="sm" aria-label="Fix before publishing">
              {listed.map((p) => (
                <List.Item key={`${p.path} ${p.message}`}>{`${p.path}: ${p.message}`}</List.Item>
              ))}
            </List>
          </Notice>
        )}

        <StepChecks clientId={clientId} step="publish" checks={found} />
        {checks.isError && (
          <Notice tone="warning" title="Couldn't load the build checks">
            <Text size="sm">Publishing checks them again.</Text>
          </Notice>
        )}

        {failed && (
          <Notice tone="error" title="Not published">
            <Text size="sm">{failed}</Text>
            {engine.length > 0 && (
              <List size="sm" aria-label="Engine messages">
                {engine.map((m, i) => (
                  <List.Item key={i}>
                    <Text size="sm" component="span" ff="monospace">
                      {m.resource}
                      {m.elements.length ? ` (${m.elements.join(", ")})` : ""}
                    </Text>
                    {`: ${m.message}`}
                  </List.Item>
                ))}
              </List>
            )}
          </Notice>
        )}
        {engineOut && !failed && <Text size="sm">{engineOut.problems.join(" ")}</Text>}
        {askEngine && (
          <Reason
            label="Why publish without the engine check?"
            description="Kept with the release. Leave it empty to try the check again."
            value={reason}
            onChange={setReason}
          />
        )}

        <Group justify="flex-end">
          <Button variant="default" onClick={close}>
            Cancel
          </Button>
          <Button loading={busy} disabled={blocked} onClick={() => void publish()}>
            Publish
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

/** "Save as template" on a published release (#227, S3-29): the release's workflow becomes a template other
 * clients and the agent can start from. The key can't change once saved; the owner names it here. */
export function SaveAsTemplate({ clientId, version }: { clientId: string; version: number }) {
  const [opened, setOpened] = useState(false);
  const [key, setKey] = useState("");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);

  function close() {
    setOpened(false);
    setFailed(null);
  }

  async function save() {
    setBusy(true);
    setFailed(null);
    try {
      await must(
        api.POST("/owner/clients/{client_id}/templates", {
          params: { path: { client_id: clientId } },
          body: { key: key.trim(), name: name.trim(), version },
        }),
      );
      notifyInfo("Template saved", `${name.trim()} is ready to start from.`);
      setKey("");
      setName("");
      close();
    } catch (e) {
      const message = e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't save the template.";
      setFailed(message);
      notifyError(message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Button size="compact-sm" variant="default" onClick={() => setOpened(true)} aria-label={`Save as template: v${version}`}>
        Save as template
      </Button>
      <Modal opened={opened} onClose={close} title={`Save v${version} as a template`}>
        <Stack>
          <TextInput
            label="Key"
            description="Letters, digits and _, starting with a letter; it can't change."
            required
            value={key}
            onChange={(e) => setKey(e.currentTarget.value)}
          />
          <TextInput label="Name" required value={name} onChange={(e) => setName(e.currentTarget.value)} />
          {failed && (
            <Notice tone="error" title="Not saved">
              <Text size="sm">{failed}</Text>
            </Notice>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button loading={busy} disabled={!key.trim() || !name.trim()} onClick={() => void save()}>
              Save template
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}
