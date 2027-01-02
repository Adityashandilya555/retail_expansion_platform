// The owner's "Move to vN" panel (issue 434, spec section 5): one release change moves the running sites of every older
// release. The preview (it asks Operaton) sorts each site by the choices: per changed rule leave the sites on their
// release, move them keeping what was decided, or move them and redo the stage; the owner may also choose per site.
// Sites that miss an approval the new release added are asked for just that one unless someone says otherwise (issue 844).
// "Start moving" opens the change and the worker carries it out, pass after pass; an open change shows its progress,
// and its choices stay editable (an edit that moves more sites is confirmed again).
import { Button, Group, Menu, Modal, Paper, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError, notifyInfo, StatusPill, type StatusTone } from "@zm/ui";
import { useState } from "react";
import { RepairSite } from "./RepairSite";
import { api, must } from "./session";
import { CASES, cap, useCaseNouns, type CaseNouns } from "./nouns";

type RecheckOut = components["schemas"]["RecheckOut"];
type OverviewOut = components["schemas"]["OverviewOut"];
type PreviewOut = components["schemas"]["PreviewOut"];
type GroupOut = components["schemas"]["GroupOut"];
type SiteOut = components["schemas"]["SiteOut"];
type ChangeIn = components["schemas"]["ChangeIn"];
type ChangePatch = components["schemas"]["ChangePatch"];
type ChangeOut = NonNullable<OverviewOut["change"]>;
export type Choice = GroupOut["choice"];
export type Outcome = SiteOut["outcome"];

export const CHANGED: Record<RecheckOut["kind"], string> = {
  decision: "Decision changed",
  route: "Route changed",
  skip_if: "Step rule changed",
  run_if: "Stage rule changed",
  approval: "Approval rule changed",
  rule_table: "Rule table changed",
};

/** The outcome strip, in its order: the label of a count, a site's outcome, its tone. */
export const OUTCOMES: { key: Outcome; count: string; site: string; tone: StatusTone }[] = [
  { key: "moves", count: "moves", site: "Moves", tone: "done" },
  { key: "moves_asking", count: "moves, asked for an approval", site: "Moves, asked for an approval", tone: "done" },
  { key: "moves_keeping", count: "moves, keeping decisions", site: "Moves, keeping decisions", tone: "done" },
  { key: "moves_reopening", count: "moves, redoing a stage", site: "Moves, redoing a stage", tone: "done" },
  { key: "stays", count: "stays", site: "Stays", tone: "queued" },
  { key: "later", count: "moves later", site: "Moves later", tone: "open" },
  { key: "fix", count: "needs a fix", site: "Needs a fix", tone: "warning" },
  { key: "finishes", count: "finishes on its release", site: "Finishes on its release", tone: "queued" },
];

const CHOICES: { value: Choice; label: string }[] = [
  { value: "leave", label: "Leave on old release" },
  { value: "keep", label: "Move, keep what was decided" },
  { value: "reopen", label: "Move, then redo the stage" },
];
/** For an approval the sites miss. */
const ASKING: typeof CHOICES = [
  { value: "ask", label: "Move, ask for it" },
  { value: "keep", label: "Move, only from now on" },
  { value: "leave", label: "Leave on old release" },
  { value: "reopen", label: "Move, then redo the stage" },
];
const SITE_CHOICES: Record<Choice, string> = { leave: "Leave", ask: "Ask", keep: "Keep", reopen: "Redo" };

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** "v5 is live. 23 sites run on older releases (v3: 15, v4: 8)." in the client's nouns. */
export function headline(o: Pick<OverviewOut, "to_version" | "older">, nouns: CaseNouns = CASES): string {
  const total = o.older.reduce((n, g) => n + g.sites, 0);
  const per = o.older.map((g) => `v${g.version}: ${g.sites}`).join(", ");
  const runs = total === 1 ? `1 ${nouns.one} runs on an older release` : `${total} ${nouns.many} run on older releases`;
  return `v${o.to_version} is live. ${runs} (${per}).`;
}

/** How many sites a preview moves now. */
export const moving = (p: PreviewOut): number => (["moves", "moves_asking", "moves_keeping", "moves_reopening"] as const).reduce((n, o) => n + (p.counts[o] ?? 0), 0);

/** The open change's progress: "12 moved · 2 moving · 3 move later". */
export const progress = (c: ChangeOut): string => `${c.moved} moved · ${c.moving} moving · ${c.counts.later ?? 0} move later`;

/** The body a preview or a new change is sent: a site that follows the rule is left out. */
export function changeIn(changed: Record<string, Choice>, sites: Record<string, Choice>, codes?: string[] | null): ChangeIn {
  return { ...(codes ? { codes } : {}), changed, sites };
}

/** The counts of a preview, one line each, as a confirmation lists them. */
function CountLines({ preview }: { preview: PreviewOut }) {
  const lines = OUTCOMES.filter((o) => (preview.counts[o.key] ?? 0) > 0);
  return (
    <Stack component="ul" gap={2} m={0} pl="md" aria-label="What happens">
      {lines.map((o) => (
        <Text component="li" size="sm" key={o.key}>
          {`${preview.counts[o.key]} ${o.count}`}
        </Text>
      ))}
    </Stack>
  );
}

function RuleCard({
  group,
  choice,
  disabled,
  onChoose,
  nouns,
}: {
  group: GroupOut;
  choice: Choice;
  disabled: boolean;
  onChoose: (c: Choice) => void;
  nouns: CaseNouns;
}) {
  const kind = group.can_ask ? "Approval missing" : (CHANGED[group.kind as RecheckOut["kind"]] ?? "Rule changed");
  const title = `${kind}: ${group.rule_name} in ${group.stage_name}`;
  return (
    <Paper withBorder p="sm" role="group" aria-label={title}>
      <Stack gap={4}>
        <Text size="sm" fw={600}>
          {title}
        </Text>
        <Text size="sm">{`${plural(group.sites.length, nouns.one, nouns.many)}: ${group.sites.join(", ")}`}</Text>
        <Stack component="ul" gap={0} m={0} pl="md">
          {group.pairs.map((p) => (
            <Text component="li" size="sm" key={`${p.was}→${p.now}`}>
              {`was ${p.was} → now ${p.now}: ${plural(p.count, nouns.one, nouns.many)}`}
            </Text>
          ))}
        </Stack>
        <SegmentedControl
          aria-label={`What happens to the ${nouns.many} of ${group.rule_name}`}
          value={choice}
          disabled={disabled}
          onChange={(v) => onChoose(v as Choice)}
          data={(group.can_ask ? ASKING : CHOICES).map((c) => ({ ...c, disabled: c.value === "reopen" && !group.can_reopen }))}
          fullWidth
        />
        {group.imported && (
          <Text size="xs" c="dimmed">
            {`These ${nouns.many} did the step before they were imported, so they aren't asked unless you say so.`}
          </Text>
        )}
        {!group.can_reopen && (
          <Text size="xs" c="dimmed">
            {`The stage can't be redone: the new rule skips it for every one of these ${nouns.many}.`}
          </Text>
        )}
        {group.set_by === "admin" && (
          <Text size="xs" c="dimmed">
            Chosen by the client admin
          </Text>
        )}
      </Stack>
    </Paper>
  );
}

function SiteMenu({ site, canAsk, disabled, onChoose }: { site: SiteOut; canAsk: boolean; disabled: boolean; onChoose: (c: Choice | "rule") => void }) {
  return (
    <Menu position="bottom-end">
      <Menu.Target>
        <Button variant="default" size="compact-sm" aria-label={`Choice for ${site.code}`} disabled={disabled}>
          {site.own ? SITE_CHOICES[site.own] : "Follows the rule"}
        </Button>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Item onClick={() => onChoose("rule")}>Follow the rule</Menu.Item>
        {canAsk && <Menu.Item onClick={() => onChoose("ask")}>Ask</Menu.Item>}
        <Menu.Item onClick={() => onChoose("leave")}>Leave</Menu.Item>
        <Menu.Item onClick={() => onChoose("keep")}>Keep</Menu.Item>
        <Menu.Item onClick={() => onChoose("reopen")} disabled={site.keep_only}>
          Redo
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

type Pending = { changed: Record<string, Choice>; sites: Record<string, Choice>; patch: ChangePatch; preview: PreviewOut };

export function ReleaseChange({ clientId }: { clientId: string }) {
  const nouns = useCaseNouns(clientId);
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const overview = useQuery({
    queryKey: ["release-change", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/release-change", path)),
    // the worker carries an open change out pass after pass: its progress is read again
    refetchInterval: (q) => (q.state.data?.change?.status === "open" ? 10_000 : false),
  });
  const open = overview.data?.change?.status === "open" ? overview.data.change : null;
  const [changed, setChanged] = useState<Record<string, Choice>>({});
  const [sites, setSites] = useState<Record<string, Choice>>({});
  // an open change's choices are the starting point (the client admin may have made some)
  const [seen, setSeen] = useState<string | null>(null);
  if (open && open.id !== seen) {
    setSeen(open.id);
    setChanged(Object.fromEntries(Object.entries(open.changed).map(([k, e]) => [k, e.choice])));
    setSites(Object.fromEntries(Object.entries(open.sites).map(([k, e]) => [k, e.choice])));
  }
  const older = (overview.data?.older.length ?? 0) > 0 && overview.data?.to_version != null;
  const body = changeIn(changed, sites, open?.codes);
  const previewKey = (b: ChangeIn) => ["release-change-preview", clientId, b];
  const fetchPreview = (b: ChangeIn) => must(api.POST("/owner/clients/{client_id}/release-change/preview", { ...path, body: b }));
  // the preview asks Operaton: once when the panel opens, then once per choice (never on a re-render or a focus)
  const preview = useQuery({
    queryKey: previewKey(body),
    enabled: older || open !== null,
    queryFn: () => fetchPreview(body),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    placeholderData: keepPreviousData,
  });
  const [filter, setFilter] = useState<Outcome | null>(null);
  const [showSites, setShowSites] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [sending, setSending] = useState(false);

  /** A choice changed. With no change open it only re-previews; an open change is PATCHed, after a confirmation when
   * the new choices move more sites than the last preview. */
  async function edit(next: { changed: Record<string, Choice>; sites: Record<string, Choice> }, patch: ChangePatch) {
    if (!open) {
      setChanged(next.changed);
      setSites(next.sites);
      return;
    }
    const nextBody = changeIn(next.changed, next.sites, open.codes);
    setSending(true);
    try {
      const found = await queries.fetchQuery({ queryKey: previewKey(nextBody), queryFn: () => fetchPreview(nextBody), staleTime: Infinity });
      if (preview.data && moving(found) > moving(preview.data)) setPending({ ...next, patch, preview: found });
      else await save({ ...next, patch });
    } catch (e) {
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't check the change.");
    } finally {
      setSending(false);
    }
  }

  async function save(next: Omit<Pending, "preview">) {
    setSending(true);
    try {
      await must(api.PATCH("/owner/clients/{client_id}/release-change", { ...path, body: next.patch }));
      setChanged(next.changed);
      setSites(next.sites);
      setPending(null);
      notifyInfo("Changed", `The next pass moves the ${nouns.many} by the new choices.`);
      await queries.invalidateQueries({
        queryKey: ["release-change", clientId],
      });
    } catch (e) {
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't change the release change.");
    } finally {
      setSending(false);
    }
  }

  function chooseGroup(key: string, choice: Choice) {
    void edit({ changed: { ...changed, [key]: choice }, sites }, { changed: { [key]: choice }, sites: {} });
  }

  function chooseSite(code: string, choice: Choice | "rule") {
    const rest = Object.fromEntries(Object.entries(sites).filter(([c]) => c !== code));
    void edit({ changed, sites: choice === "rule" ? rest : { ...rest, [code]: choice } }, { changed: {}, sites: { [code]: choice } });
  }

  async function start() {
    setSending(true);
    try {
      await must(api.POST("/owner/clients/{client_id}/release-change", { ...path, body: changeIn(changed, sites) }));
      setConfirming(false);
      notifyInfo("Moving", `The ${nouns.many} move to v${overview.data?.to_version} pass after pass, starting within a minute.`);
      await queries.invalidateQueries({
        queryKey: ["release-change", clientId],
      });
    } catch (e) {
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't start moving.");
    } finally {
      setSending(false);
    }
  }

  async function stop() {
    setSending(true);
    try {
      const { error } = await api.POST("/owner/clients/{client_id}/release-change/stop", path);
      if (error) {
        notifyError(error.detail ?? "Couldn't stop moving.");
        return;
      }
      notifyInfo("Stopped", "Nothing new moves; a move already running finishes.");
      await queries.invalidateQueries({ queryKey: ["release-change", clientId] });
    } finally {
      setSending(false);
    }
  }

  if (overview.isError)
    return (
      <Notice tone="error" title={`Couldn't read the running ${nouns.many}`}>
        <Text size="sm">{overview.error.message}</Text>
      </Notice>
    );
  if (!overview.data) return null;
  if (!older && !open) return <Text size="sm">{`Every running ${nouns.one} is on the active release.`}</Text>;

  const p = preview.data;
  const shown = (p?.sites ?? []).filter((s) => filter === null || s.outcome === filter);
  const filterLabel = OUTCOMES.find((o) => o.key === filter);
  return (
    <Stack gap="sm" component="section" aria-label={`Move to v${overview.data.to_version}`}>
      <Group justify="space-between">
        <Title order={3} size="h4">
          Move to v{overview.data.to_version}
        </Title>
        <Button variant="default" size="compact-sm" loading={preview.isFetching} onClick={() => void preview.refetch()}>
          Check again
        </Button>
      </Group>
      {older && <Text size="sm">{headline(overview.data, nouns)}</Text>}
      {preview.isError && (
        <Notice tone="error" title={`Couldn't check the ${nouns.many}`}>
          <Text size="sm">{preview.error.message}</Text>
        </Notice>
      )}
      {!p && preview.isFetching && <Text size="sm">{`Checking each ${nouns.one}…`}</Text>}
      {p && (
        <>
          <Group gap="xs" role="group" aria-label="Outcomes">
            {OUTCOMES.map((o) => {
              const n = p.counts[o.key] ?? 0;
              return (
                <Button
                  key={o.key}
                  size="compact-sm"
                  variant={filter === o.key ? "filled" : "default"}
                  aria-pressed={filter === o.key}
                  disabled={n === 0}
                  onClick={() => {
                    setFilter(filter === o.key ? null : o.key);
                    setShowSites(true);
                  }}
                >
                  {`${n} ${o.count}`}
                </Button>
              );
            })}
          </Group>

          {p.groups.length > 0 && (
            <Stack gap="xs">
              <Title order={4} size="h5">
                Changed rules
              </Title>
              <Text size="sm">
                {`These ${nouns.many} passed a rule the new release decides differently. By default the ones that miss an approval it added are asked for it, and the others stay on their release.`}
              </Text>
              {p.groups.map((g) => (
                <RuleCard
                  key={g.key}
                  group={g}
                  choice={changed[g.key] ?? g.choice}
                  disabled={sending}
                  onChoose={(c) => chooseGroup(g.key, c)}
                  nouns={nouns}
                />
              ))}
            </Stack>
          )}

          {(p.asked.length > 0 || p.not_run.length > 0) && (
            <Stack gap="xs">
              <Title order={4} size="h5">
                After the move
              </Title>
              {p.asked.length > 0 && (
                <Stack component="ul" gap={2} m={0} pl="md" aria-label="Missing details asked">
                  {p.asked.map((a) => (
                    <Text component="li" size="sm" key={a.label}>
                      {`${plural(a.sites.length, `${nouns.one} is`, `${nouns.many} are`)} asked for ${a.label}: ${a.sites.join(", ")}`}
                    </Text>
                  ))}
                </Stack>
              )}
              {p.not_run.length > 0 && (
                <>
                  <Text size="sm">{`New steps these ${nouns.many} won't run, since they are past them. Once a ${nouns.one} moved, its stage can be reopened under Moves.`}</Text>
                  <Stack component="ul" gap={2} m={0} pl="md" aria-label="New steps not run">
                    {p.not_run.flatMap((st) =>
                      st.steps.map((s) => (
                        <Text component="li" size="sm" key={`${st.stage}/${s.task}`}>
                          {`${s.name} (${st.stage_name}): ${s.sites.join(", ")}`}
                        </Text>
                      )),
                    )}
                  </Stack>
                </>
              )}
            </Stack>
          )}

          <Group gap="xs">
            <Button variant="subtle" size="compact-sm" aria-expanded={showSites} onClick={() => setShowSites(!showSites)}>
              {showSites ? `Hide the ${nouns.many}` : `Show all ${plural(p.sites.length, nouns.one, nouns.many)}`}
            </Button>
            {filterLabel && (
              <Button variant="subtle" size="compact-sm" onClick={() => setFilter(null)}>
                {`Showing: ${filterLabel.count}. Show all`}
              </Button>
            )}
          </Group>
          {showSites && (
            <DataTable<SiteOut>
              caption={filterLabel ? `${cap(nouns.many)}: ${filterLabel.count}` : `${cap(nouns.many)} on older releases`}
              rows={shown}
              rowKey={(s) => s.code}
              columns={[
                { key: "code", header: cap(nouns.one) },
                {
                  key: "version",
                  header: "Release",
                  render: (s) => `v${s.version}`,
                },
                {
                  key: "stages",
                  header: "Stage",
                  render: (s) => s.stages.join(", ") || "—",
                },
                {
                  key: "outcome",
                  header: "Outcome",
                  render: (s) => {
                    const o = OUTCOMES.find((x) => x.key === s.outcome);
                    return (
                      <Stack gap={2}>
                        <StatusPill tone={o?.tone ?? "queued"}>{o?.site ?? s.outcome}</StatusPill>
                        <Text size="xs">{s.reason}</Text>
                      </Stack>
                    );
                  },
                },
                {
                  key: "choice",
                  header: "Choice",
                  render: (s) => (s.groups.length > 0 ? <SiteMenu site={{ ...s, own: sites[s.code] ?? null }} canAsk={p.groups.some((g) => g.can_ask && s.groups.includes(g.key))} disabled={sending} onChoose={(c) => chooseSite(s.code, c)} /> : "—"),
                },
                { key: "repair", header: "Repair", render: (s) => (s.outcome === "fix" ? <RepairSite clientId={clientId} code={s.code} /> : "—") },
              ]}
            />
          )}
        </>
      )}

      {open ? (
        <Group gap="xs" role="status">
          <StatusPill tone="open">Moving</StatusPill>
          <Text size="sm">{progress(open)}</Text>
          <Button variant="default" loading={sending} onClick={() => void stop()}>
            Stop moving
          </Button>
        </Group>
      ) : (
        <Group>
          <Button disabled={!p || p.sites.length === 0 || preview.isFetching} onClick={() => setConfirming(true)}>
            Start moving
          </Button>
        </Group>
      )}

      <Modal opened={confirming} onClose={() => setConfirming(false)} title={`Start moving to v${overview.data.to_version}?`}>
        <Stack>
          {p && <CountLines preview={p} />}
          <Text size="sm">
            {`${cap(nouns.many)} that move continue on v${overview.data.to_version}'s forms, labels and stages from the step they are on. `}
            {`${cap(nouns.many)} that can't move yet are picked up once they can. Moves can't be undone; to go back, publish the old configuration again.`}
          </Text>
          {(p?.counts.moves_reopening ?? 0) > 0 && (
            <Text size="sm">{`Once a ${nouns.one} moved, its stage with the changed rule starts again from its first step, and its open steps there are cancelled.`}</Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button loading={sending} onClick={() => void start()}>
              Start moving
            </Button>
          </Group>
        </Stack>
      </Modal>

      <Modal opened={pending !== null} onClose={() => setPending(null)} title={`Move more ${nouns.many}?`}>
        {pending && (
          <Stack>
            <Text size="sm">{`With this choice ${plural(moving(pending.preview), `${nouns.one} moves`, `${nouns.many} move`)} now, ${moving(pending.preview) - (p ? moving(p) : 0)} more than before:`}</Text>
            <CountLines preview={pending.preview} />
            <Text size="sm">Moves can't be undone.</Text>
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setPending(null)}>
                Cancel
              </Button>
              <Button loading={sending} onClick={() => void save(pending)}>
                Move them
              </Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}
