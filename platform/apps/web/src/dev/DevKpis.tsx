// /dev/kpis (dev server only, never in production builds): the KPI template library by purpose, in any palette, accent,
// tone, scheme and motion. `?shot=S01` draws one of the fixed sets the design review compares with its references.
import { Box, Button, Group, SegmentedControl, Select, SimpleGrid, Stack, Text, Title, UnstyledButton } from "@mantine/core";
import { KPI_PLAY, KPI_PURPOSES, KPI_TEMPLATES, KpiCard, kpiTemplate, templatesFor, type KpiPlay, type KpiShape, type KpiTemplate } from "@zm/blocks/kpis";
import { ACCENTS, KPI_TONES, kpiToneVariables, PRESETS, ZmProvider, type Accent, type KpiTone } from "@zm/ui";
import { useMantineTheme } from "@mantine/core";
import { RotateCcw } from "lucide-react";
import { useState, type CSSProperties } from "react";
import "./kpis.css";

const TONE_WORDS: Record<KpiTone, string> = { plain: "Panel", soft: "Tint", solid: "Accent", deep: "Menu colour", bright: "Highlight" };
/** An accent for each purpose, for a page that tells them apart by colour. */
const BY_PURPOSE: Record<string, Accent> = { discovery: "terracotta", deals: "ocean", money: "brass", build: "teal", launch: "plum", follow_up: "pink" };
const NOUNS = { site: { one: "site", many: "sites" }, store: { one: "store", many: "stores" }, outlet: { one: "outlet", many: "outlets" } };

/** A sample's change, in words. */
function deltaOf({ sample, better, unit }: KpiTemplate) {
  const d = sample.delta;
  if (!d) return null;
  return { text: `${d > 0 ? "+" : "−"}${Math.abs(d)}${unit === "%" ? " pts" : better && !unit ? " %" : ""}`, up: d > 0, good: better ? (better === "more") === d > 0 : null };
}

function Sample({ template, tone, accent, play, nouns }: { template: KpiTemplate; tone: KpiTone; accent?: Accent; play: KpiPlay; nouns?: keyof typeof NOUNS }) {
  const [round, setRound] = useState(0);
  return (
    <UnstyledButton h="100%" display="block" w="100%" onClick={() => setRound((n) => n + 1)}>
      <KpiCard key={`${round}`} template={template} data={template.sample} delta={deltaOf(template)} tone={tone} accent={accent} play={play} nouns={NOUNS[nouns ?? "site"]} opens />
    </UnstyledButton>
  );
}

/** Five dots, one per tone, in the look's own colours. */
function TonePicker({ value, accent, label, onChange }: { value: KpiTone; accent?: Accent; label: string; onChange: (t: KpiTone) => void }) {
  const theme = useMantineTheme();
  return (
    <span role="radiogroup" aria-label={`Card colour of ${label}`} className="dev-tones">
      {KPI_TONES.map((t) => (
        <button key={t} type="button" role="radio" aria-checked={t === value} aria-label={TONE_WORDS[t]} title={TONE_WORDS[t]} style={kpiToneVariables(theme, t, accent) as CSSProperties} onClick={() => onChange(t)} />
      ))}
    </span>
  );
}

const SHOTS: Record<string, { keys: string[]; preset: string; accent?: Accent; tones?: KpiTone[]; cols: number; width: number }> = {
  S01: { keys: ["overdue_tasks", "support_tickets"], preset: "linen", cols: 2, width: 838 },
  S02: { keys: ["nearest_rival", "case_pipeline", "cases_qualified", "active_markets"], preset: "linen", cols: 2, width: 860 },
  S03: { keys: ["upcoming_openings", "on_time_openings"], preset: "rose", accent: "plum", cols: 2, width: 838 },
  S04: { keys: ["cases_launched", "offer_to_launch", "in_department", "overdue_cases"], preset: "midnight", tones: ["deep", "bright", "solid", "soft"], cols: 4, width: 1288 },
  S05: { keys: ["catchment_covered", "offer_conversion", "leases_signed", "awaiting_approval"], preset: "harbor", cols: 2, width: 838 },
  S07: { keys: ["cases_by_city", "rejected_by_reason", "site_score", "days_to_approve"], preset: "linen", cols: 2, width: 860 },
  S08: { keys: ["rent_to_sales", "closed_by_reason", "spend_by_head", "days_by_stage"], preset: "harbor", cols: 2, width: 860 },
  S09: { keys: ["cases_in_fit_out", "launches_against_plan", "cases_by_status", "rent_to_sales"], preset: "midnight", tones: ["solid", "plain", "deep", "bright"], cols: 2, width: 860 },
  S06: { keys: ["budget_used", "fit_out_progress", "stores_trading", "days_in_stage"], preset: "sage", cols: 2, width: 838 },
};

/** The latest additions, shown together at the top until they are agreed. */
const NEW = ["cases_by_city", "rejected_by_reason", "site_score", "days_to_approve", "rent_to_sales", "closed_by_reason", "spend_by_head", "days_by_stage", "cases_in_fit_out", "launches_against_plan", "cases_by_status"];

/** KPIs as a release defines them, for the choice of templates at compile time. */
const RELEASE: { key: string; label: string; shape: KpiShape }[] = [
  { key: "launched", label: "Sites launched: a count per month", shape: { type: "count", per: "month" } },
  { key: "duration", label: "LOI to launch: days, per month", shape: { type: "duration", per: "month" } },
  { key: "overdue", label: "Overdue sites: of all open ones", shape: { type: "overdue", of: "open_sites" } },
  { key: "open_by", label: "Open sites, split by department", shape: { type: "open", by: "department", of: "open_sites" } },
  { key: "capex", label: "Capex: a sum against a budget", shape: { type: "sum", of: "approved_capex" } },
  { key: "stage", label: "Median days per stage", shape: { type: "stage_duration" } },
];

function Gallery({ accent, perPurpose, play, tone, nouns }: { accent?: Accent; perPurpose: boolean; play: KpiPlay; tone: KpiTone; nouns: keyof typeof NOUNS }) {
  const [own, setOwn] = useState<Record<string, KpiTone>>({});
  const [picked, setPicked] = useState(RELEASE[0]?.key ?? "");
  const shape = RELEASE.find((r) => r.key === picked)?.shape ?? { type: "count" };
  const strip = ["cases_launched", "offer_to_launch", "in_department", "overdue_cases", "cost_per_case"];
  const card = (t: KpiTemplate) => {
    const a = perPurpose ? BY_PURPOSE[t.purpose] : accent;
    return (
      <Stack key={t.key} gap={8}>
        <Box flex={1}>
          <Sample template={t} tone={own[t.key] ?? tone} accent={a} play={play} nouns={nouns} />
        </Box>
        <Group justify="space-between" px={4}>
          <Text size="xs" c="dimmed">
            {t.drawing.replaceAll("_", " ")}
          </Text>
          <TonePicker value={own[t.key] ?? tone} accent={a} label={t.label} onChange={(x) => setOwn((o) => ({ ...o, [t.key]: x }))} />
        </Group>
      </Stack>
    );
  };
  return (
    <Stack gap={48}>
      <section>
        <Title order={2} size="h3">
          One palette, five card colours
        </Title>
        <Text c="dimmed" mb="md">
          Each colour is a part of the palette, so a card never leaves the client&apos;s look. Every figure on this page is a sample.
        </Text>
        <Box className="dev-strip">
          {strip.map((key, i) => {
            const template = kpiTemplate(key);
            const t = (["deep", "bright", "solid", "soft", "plain"] as const)[i] ?? "plain";
            return template && <Sample key={key} template={template} tone={t} accent={accent} play={play} nouns={nouns} />;
          })}
        </Box>
      </section>
      <section aria-labelledby="p-new">
        <Title order={2} size="h3" id="p-new">
          New: {NEW.length} more templates
        </Title>
        <Text c="dimmed" mb="md">
          For review. Each is also in its own group below, with the 24 from the first round.
        </Text>
        <Box className="dev-grid">{KPI_TEMPLATES.filter((t) => NEW.includes(t.key)).map(card)}</Box>
      </section>
      {KPI_PURPOSES.map((p) => (
        <section key={p.key} aria-labelledby={`p-${p.key}`}>
          <Title order={2} size="h3" id={`p-${p.key}`}>
            {p.label}
          </Title>
          <Text c="dimmed" mb="md">
            {p.description}
          </Text>
          <Box className="dev-grid">
            {KPI_TEMPLATES.filter((t) => t.purpose === p.key).map(card)}
          </Box>
        </section>
      ))}
      <section>
        <Title order={2} size="h3">
          Picked at compile time
        </Title>
        <Text c="dimmed" mb="md">
          For a KPI as a release defines it, the library returns the templates that suit it, best first.
        </Text>
        <Select aria-label="KPI" maw={360} mb="md" allowDeselect={false} value={picked} onChange={(v) => v && setPicked(v)} data={RELEASE.map((r) => ({ value: r.key, label: r.label }))} />
        <Box className="dev-grid">
          {templatesFor(shape)
            .slice(0, 3)
            .map((t) => (
              <Sample key={t.key} template={t} tone={tone} accent={accent} play={play} nouns={nouns} />
            ))}
        </Box>
      </section>
    </Stack>
  );
}

export default function DevKpis() {
  const shot = SHOTS[new URLSearchParams(window.location.search).get("shot") ?? ""];
  const [preset, setPreset] = useState("linen");
  const [accent, setAccent] = useState("look");
  const [scheme, setScheme] = useState<"light" | "dark">("light");
  const [tone, setTone] = useState<KpiTone>("plain");
  const [play, setPlay] = useState<KpiPlay>("always");
  const [nouns, setNouns] = useState<keyof typeof NOUNS>("site");
  const [round, setRound] = useState(0);
  if (shot) {
    const asked = new URLSearchParams(window.location.search);
    const dark = asked.get("scheme") === "dark" ? "dark" : "light";
    const still = asked.get("play") === "still";
    const data = asked.get("data"); // other figures than the samples, as JSON
    return (
      <ZmProvider look={{ theme: shot.preset, accent: shot.accent, scheme: dark }}>
        <Box className="zm-canvas" p={16} w={shot.width} id="shot">
          <SimpleGrid cols={shot.cols} spacing={14}>
            {shot.keys.map((key, i) => {
              const t = kpiTemplate(key);
              const other = t && data && { ...t, sample: { ...t.sample, ...(JSON.parse(data) as Partial<typeof t.sample>) } };
              return t && <Sample key={key} template={other || t} tone={shot.tones?.[i] ?? "plain"} play={still ? "still" : "always"} />;
            })}
          </SimpleGrid>
        </Box>
      </ZmProvider>
    );
  }
  const own = (PRESETS[preset] ?? PRESETS["quartz"])?.defaultAccent;
  const picked = (ACCENTS as readonly string[]).includes(accent) ? (accent as Accent) : undefined;
  return (
    <ZmProvider look={{ theme: preset, accent: picked ?? own, scheme }}>
      <Box className="zm-canvas" mih="100vh">
        <header className="dev-bar">
          <Title order={1} size="h4">
            KPI templates
          </Title>
          <Group gap="xs" align="flex-end">
            <Select size="xs" w={150} label="Palette" allowDeselect={false} value={preset} onChange={(v) => v && setPreset(v)} data={Object.values(PRESETS).map((p) => ({ value: p.key, label: p.label }))} />
            <Select
              size="xs"
              w={150}
              label="Accent"
              allowDeselect={false}
              value={accent}
              onChange={(v) => v && setAccent(v)}
              data={[{ value: "look", label: "The palette's own" }, { value: "purpose", label: "One per purpose" }, ...ACCENTS.map((a) => ({ value: a, label: a.charAt(0).toUpperCase() + a.slice(1) }))]}
            />
            <Select size="xs" w={130} label="Card colour" allowDeselect={false} value={tone} onChange={(v) => v && setTone(v as KpiTone)} data={KPI_TONES.map((t) => ({ value: t, label: TONE_WORDS[t] }))} />
            <Select size="xs" w={110} label="Called" allowDeselect={false} value={nouns} onChange={(v) => v && setNouns(v as keyof typeof NOUNS)} data={Object.entries(NOUNS).map(([value, n]) => ({ value, label: n.many.charAt(0).toUpperCase() + n.many.slice(1) }))} />
            <SegmentedControl size="xs" aria-label="Scheme" value={scheme} onChange={(v) => setScheme(v as "light" | "dark")} data={[{ value: "light", label: "Light" }, { value: "dark", label: "Dark" }]} />
            <SegmentedControl
              size="xs"
              aria-label="Motion"
              value={play}
              onChange={(v) => setPlay(v as KpiPlay)}
              data={KPI_PLAY.map((v) => ({ value: v, label: { still: "Still", once: "Arrive only", hover: "On hover", always: "Always" }[v] }))}
            />
            <Button size="xs" variant="light" leftSection={<RotateCcw size={14} />} onClick={() => setRound((n) => n + 1)}>
              Play again
            </Button>
          </Group>
        </header>
        <Box component="main" maw={1240} mx="auto" px={20} py={32}>
          <Gallery key={round} accent={picked} perPurpose={accent === "purpose"} play={play} tone={tone} nouns={nouns} />
        </Box>
      </Box>
    </ZmProvider>
  );
}
