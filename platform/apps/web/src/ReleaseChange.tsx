// "Sites on an older release" on Needs attention (issue 434): the client admin moves running sites to the live release with
// one decision, a release change, which the worker carries out pass after pass. Two questions: which sites, and for each
// rule the new release would decide differently, leave its sites on their release or move them keeping what was decided;
// the sites that miss an approval it added are asked for it, unless the admin says otherwise (issue 844).
// The preview asks the process engine, so it loads on Review, never with the page. Redoing a stage, per-site choices and
// repairs stay the Z-Matrix team's: a rule they set to redo is shown, read-only.
import { Anchor, Button, Group, Modal, MultiSelect, Paper, Radio, Stack, Text, Title } from "@mantine/core";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo, TONE_COLORS } from "@zm/ui";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { must } from "./People";
import { api } from "./session";

type Overview = components["schemas"]["OverviewOut"];
type Change = NonNullable<Overview["change"]>;
type Preview = components["schemas"]["PreviewOut"];
type Site = Preview["sites"][number];
type Choice = "leave" | "ask" | "keep";

export const RELEASE_CHANGE = ["app", "admin", "attention", "release-change"];
/** While a change is open the worker moves sites: its progress is looked at again within this. */
const POLL_MS = 10_000;

const n = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`;
const sum = (counts: Preview["counts"], ...outcomes: string[]) => outcomes.reduce((t, o) => t + (counts[o] ?? 0), 0);

/** Each line of "What happens", with its sites. */
function lines(p: Preview) {
  const of = (test: (s: Site) => boolean) => p.sites.filter(test);
  const finishes = of((s) => s.outcome === "finishes");
  const versions = [...new Set(finishes.map((s) => s.version))].sort((a, b) => a - b);
  return [
    { key: "now", sites: of((s) => s.outcome.startsWith("moves")), text: (c: number) => `${n(c, "moves", "move")} now`, why: false },
    { key: "stays", sites: of((s) => s.outcome === "stays"), text: (c: number) => (c === 1 ? "1 stays on its release" : `${c} stay on their release`), why: false },
    {
      key: "later",
      sites: of((s) => s.outcome === "later"),
      text: (c: number) => (c === 1 ? "1 moves once it's past its current step" : `${c} move once they're past their current step`),
      why: true,
    },
    { key: "fix", sites: of((s) => s.outcome === "fix"), text: (c: number) => `${n(c, "needs", "need")} a fix`, why: true },
    ...versions.map((v) => ({
      key: `finishes-${v}`,
      sites: finishes.filter((s) => s.version === v),
      text: (c: number) => `${n(c, "finishes", "finish")} on v${v}`,
      why: false,
    })),
  ].filter((l) => l.sites.length > 0);
}

const summary = (p: Preview) => lines(p).map((l) => l.text(l.sites.length)).join(" · ");

const caseLink = (code: string) => (
  <Anchor key={code} component={Link} to={`/app/cases/${encodeURIComponent(code)}`} size="sm">
    {code}
  </Anchor>
);

/** A line that opens to its sites. */
function Expand({ label, children }: { label: ReactNode; children: ReactNode }) {
  return (
    <details>
      <Text component="summary" size="sm" style={{ cursor: "pointer" }}>
        {label}
      </Text>
      <Stack gap={2} pl="md" pt={4}>
        {children}
      </Stack>
    </details>
  );
}

/** Why a site doesn't move now; an approver nobody holds is added in People. */
function Why({ site }: { site: Site }) {
  return (
    <Text size="sm">
      {caseLink(site.code)}: {site.reason}
      {site.outcome === "fix" && /approver/i.test(site.reason) && (
        <>
          {": "}
          <Anchor component={Link} to="/app/admin/people" size="sm">
            add one in People
          </Anchor>
        </>
      )}
    </Text>
  );
}

function Happens({ preview }: { preview: Preview }) {
  return (
    <Stack gap={4} component="section" aria-label="What happens">
      <Title order={3} size="h5">
        What happens
      </Title>
      {lines(preview).map((l) => (
        <Expand key={l.key} label={l.text(l.sites.length)}>
          {l.why ? l.sites.map((s) => <Why key={s.code} site={s} />) : <Group gap="xs">{l.sites.map((s) => caseLink(s.code))}</Group>}
        </Expand>
      ))}
      {preview.asked.length > 0 && (
        <>
          <Title order={3} size="h5" mt="xs">
            After the move
          </Title>
          {preview.asked.map((a) => (
            <Expand key={a.label} label={`${n(a.sites.length, "site", "sites")} will be asked for ${a.label} (Missing details, below)`}>
              <Group gap="xs">{a.sites.map(caseLink)}</Group>
            </Expand>
          ))}
        </>
      )}
    </Stack>
  );
}

type RuleGroup = Preview["groups"][number];

/** One changed rule, or one approval the sites miss, in plain words, with its choice; a rule the Z-Matrix team redoes has none. */
function Rule({ group, redo, choice, set }: { group: RuleGroup; redo: boolean; choice: Choice; set: (c: Choice) => void }) {
  const count = group.sites.length;
  const pairs = group.pairs.map((p) => (group.pairs.length > 1 ? `${p.count}: ${p.was}, now ${p.now}` : `${p.was}; now ${p.now}`)).join(" · ");
  return (
    <Paper withBorder p="sm">
      <Stack gap="xs">
        <Text size="sm" fw={600}>
          {group.can_ask
            ? `${group.rule_name}: ${n(count, "site", "sites")} passed the step ${group.imported ? "before the import" : "before this approval was added"}. Ask for it now?`
            : `${group.rule_name} in ${group.stage_name}: ${n(count, "site was", "sites were")} decided under the old rule (${pairs}).`}
        </Text>
        <Expand label="Sites">
          <Group gap="xs">{group.sites.map(caseLink)}</Group>
        </Expand>
        {redo ? (
          <Text size="sm" c="dimmed">
            The Z-Matrix team redoes this stage after the move
          </Text>
        ) : (
          <Radio.Group value={choice} onChange={(v) => set(v as Choice)} aria-label={`${group.rule_name} in ${group.stage_name}`}>
            <Stack gap={4}>
              {group.can_ask && <Radio value="ask" label="Move them and ask for the approval" description="A stage that needs it waits; everything else goes on" />}
              {group.can_ask && <Radio value="keep" label="Move them, only from now on" description="These sites never need it" />}
              <Radio value="leave" label="Leave them on their release" />
              {!group.can_ask && <Radio value="keep" label="Move them, keep what was decided" />}
            </Stack>
          </Radio.Group>
        )}
      </Stack>
    </Paper>
  );
}

/** Each rule's choice, from the open change; a rule not named follows its default, which the preview says. */
const choicesOf = (change: Change | null): Record<string, Choice> =>
  Object.fromEntries(Object.entries(change?.changed ?? {}).flatMap(([k, e]) => (e.choice === "reopen" ? [] : [[k, e.choice]])));

function Section({ overview, open }: { overview: Overview; open: Change | null }) {
  const queries = useQueryClient();
  const [mode, setMode] = useState<"all" | "choose">(open?.codes ? "choose" : "all");
  const [picked, setPicked] = useState<string[]>(open?.codes ?? []);
  const [changed, setChanged] = useState<Record<string, Choice>>(() => choicesOf(open));
  const [reviewed, setReviewed] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | undefined>();
  const redo = new Set(Object.entries(open?.changed ?? {}).flatMap(([k, e]) => (e.choice === "reopen" ? [k] : [])));
  const codes = mode === "choose" && picked.length > 0 ? picked : null;
  const body = { codes, changed, sites: {} };
  const preview = useQuery({
    queryKey: [...RELEASE_CHANGE, "preview", body],
    queryFn: () => must(api.POST("/app/admin/release-change/preview", { body })),
    enabled: reviewed,
    placeholderData: keepPreviousData,
  });
  // the codes to choose from: every site any preview listed (a preview of chosen sites lists only them)
  const known = new Set(picked);
  for (const [, p] of queries.getQueriesData<Preview>({ queryKey: [...RELEASE_CHANGE, "preview"] })) for (const s of p?.sites ?? []) known.add(s.code);
  const total = overview.older.reduce((t, o) => t + o.sites, 0);
  const was = choicesOf(open);
  const edits = Object.fromEntries(Object.entries(changed).filter(([k, c]) => !redo.has(k) && was[k] !== c));
  const scopeEdited = JSON.stringify(open?.codes ?? null) !== JSON.stringify(codes);
  const dirty = open !== null && (scopeEdited || Object.keys(edits).length > 0);

  const send = async (what: "open" | "edit" | "stop") => {
    setBusy(true);
    setFailed(undefined);
    try {
      const { error, response } =
        what === "open"
          ? await api.POST("/app/admin/release-change", { body })
          : what === "edit"
            ? await api.PATCH("/app/admin/release-change", { body: { codes, changed: edits, sites: {} } })
            : await api.POST("/app/admin/release-change/stop");
      if (!response.ok) {
        const why = (error as { detail?: string } | undefined)?.detail ?? "Couldn't do it.";
        if (what === "open") setFailed(why);
        else notifyError(why);
        return;
      }
      if (what === "open") notifyInfo("Moving sites", "Sites move in the background; the ones that can't yet move once they can.");
      else if (what === "edit") notifyInfo("Saved", "The next pass follows the new choices.");
      else notifyInfo("Stopped", "A move already running finishes; nothing new starts.");
      setConfirming(false);
      await queries.invalidateQueries({ queryKey: RELEASE_CHANGE });
    } catch {
      notifyError("Couldn't do it."); // the network
    } finally {
      setBusy(false);
    }
  };

  const p = reviewed ? preview.data : undefined;
  const moveNow = p ? sum(p.counts, "moves", "moves_asking", "moves_keeping", "moves_reopening") : 0;
  return (
    <Stack gap="sm">
      <Title order={2} size="h4">
        Sites on an older release
      </Title>
      <Text size="sm" c="dimmed">
        {overview.to_version !== null && `v${overview.to_version} is live. `}
        {total > 0 && `${n(total, "site runs", "sites run")} on older releases (${overview.older.map((o) => `v${o.version}: ${o.sites}`).join(", ")}).`}
      </Text>
      {open && (
        <Group gap="sm">
          <Text size="sm" fw={600} role="status">
            {open.moved} moved · {open.moving} moving · {open.counts.later ?? 0} move later
          </Text>
          <Button variant="default" size="compact-sm" loading={busy} onClick={() => void send("stop")}>
            Stop moving
          </Button>
        </Group>
      )}
      <Radio.Group
        label="Which sites?"
        value={mode}
        onChange={(v) => {
          setMode(v as "all" | "choose");
          if (v === "choose") setReviewed(true); // the codes come from the preview
        }}
      >
        <Group gap="md" mt={4}>
          <Radio value="all" label={total > 0 ? `All ${n(total, "site", "sites")}` : "All sites"} />
          <Radio value="choose" label="Choose sites" />
        </Group>
      </Radio.Group>
      {mode === "choose" && (
        <MultiSelect label="Sites" placeholder={known.size > 0 ? "Pick sites" : "Loading the sites…"} data={[...known].sort((a, b) => a.localeCompare(b))} value={picked} onChange={setPicked} searchable clearable maw={520} />
      )}
      {!reviewed ? (
        <Group>
          <Button variant="default" onClick={() => setReviewed(true)}>
            Review
          </Button>
        </Group>
      ) : preview.isError ? (
        <Group gap="xs">
          <Text size="sm">Couldn't work out what would move.</Text>
          <Button variant="default" size="compact-sm" onClick={() => void preview.refetch()}>
            Retry
          </Button>
        </Group>
      ) : !p ? (
        <Text size="sm" c="dimmed">
          Working out what would move…
        </Text>
      ) : (
        <>
          {p.groups.length > 0 && (
            <Stack gap="xs">
              <Title order={3} size="h5">
                The new release decides these differently
              </Title>
              {p.groups.map((g) => (
                <Rule key={g.key} group={g} redo={redo.has(g.key)} choice={changed[g.key] ?? (g.choice === "reopen" ? "leave" : g.choice)} set={(c) => setChanged((was) => ({ ...was, [g.key]: c }))} />
              ))}
            </Stack>
          )}
          <Happens preview={p} />
        </>
      )}
      {open ? (
        dirty && (
          <Group>
            <Button loading={busy} disabled={mode === "choose" && picked.length === 0} onClick={() => void send("edit")}>
              Save changes
            </Button>
          </Group>
        )
      ) : (
        p && (
          <Group>
            <Button disabled={mode === "choose" && picked.length === 0} onClick={() => setConfirming(true)}>
              Move sites
            </Button>
          </Group>
        )
      )}
      {p && (
        <Modal opened={confirming} onClose={() => setConfirming(false)} title="Move sites">
          <Stack gap="sm">
            <Text size="sm">{summary(p)}.</Text>
            <Text size="sm">
              {moveNow > 0 ? `${n(moveNow, "site moves", "sites move")} to v${p.to_version} now. ` : ""}Sites that can't move yet move once they can. Moves can't be undone.
            </Text>
            {failed && (
              <Text size="sm" c={TONE_COLORS.error} role="alert">
                {failed}
              </Text>
            )}
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setConfirming(false)}>
                Cancel
              </Button>
              <Button loading={busy} onClick={() => void send("open")}>
                Move sites
              </Button>
            </Group>
          </Stack>
        </Modal>
      )}
    </Stack>
  );
}

/** Shows only while a site runs on an older release or a release change is open. */
export function ReleaseChange() {
  const found = useQuery({
    queryKey: RELEASE_CHANGE,
    queryFn: () => must(api.GET("/app/admin/release-change")),
    refetchInterval: (q) => (q.state.data?.change?.status === "open" ? POLL_MS : false),
  });
  const o = found.data;
  const open = o?.change?.status === "open" ? o.change : null;
  if (!o || (o.older.length === 0 && !open)) return null; // an error hides it too: there may be nothing to move
  return <Section key={open?.id ?? "none"} overview={o} open={open} />;
}
