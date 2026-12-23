// /dev/ui (dev server only, never in production builds): every @zm/ui extra, @zm/forms on real compiled forms
// and a sample of Mantine inputs, with the live preset cards as the preset switcher; the top bar's appearance menu
// switches scheme and accent.
import {
  Alert,
  Badge,
  Box,
  Button,
  Checkbox,
  Code,
  Group,
  NumberInput,
  Paper,
  Radio,
  SegmentedControl,
  Select,
  SimpleGrid,
  Skeleton,
  Stack,
  Text,
  TextInput,
  UnstyledButton,
  Textarea,
  Title,
} from "@mantine/core";
import { ZmForm } from "@zm/forms";
import { sampleAllocate, sampleApprovalWithTargets, sampleDdChecklist, sampleFitOut, sampleLease, sampleLicences, samplePeople, sampleRejectReasons } from "@zm/forms/samples";
import {
  AppFrame,
  BrandImage,
  DataTable,
  FILLER_SEEDS,
  Monogram,
  Composer,
  CopyCode,
  InviteLink,
  Tokens,
  Notice,
  notifyError,
  Num,
  PageHeader,
  PresetPicker,
  SignInForm,
  StageTracker,
  StatusPill,
  MOTION_LEVELS,
  MotionScope,
  useViewTransition,
  ZmProvider,
  type MotionLevel,
} from "@zm/ui";
import { sampleColumns as columns, sampleNav as nav, sampleSites as sites, sampleStages as stages, type SampleSite } from "@zm/ui/samples";
import { useState, type CSSProperties, type ReactNode } from "react";

/** Every motion pattern (S3-37) at the level picked above it; "Play again" remounts it. */
function MotionDemo() {
  const transition = useViewTransition();
  const [count, setCount] = useState(36);
  const [page, setPage] = useState<"Home" | "Sites">("Home");
  const [rows, setRows] = useState(sites);
  const refetch = () =>
    setRows((r) => [{ ...sites[0], code: `MX-${String(r.length + 1).padStart(4, "0")}`, name: "New site", days: 0 } as SampleSite, ...r]);
  return (
    <Stack gap="lg">
      <div>
        <Text fw={600} size="sm" mb="xs">
          Blocks fade and rise in, in page order
        </Text>
        <SimpleGrid cols={{ base: 1, sm: 3 }}>
          {["First block", "Second block", "Third block"].map((label, i) => (
            <div key={label} className="zm-enter" style={{ "--i": i } as CSSProperties}>
              <Paper withBorder p="md">
                <Text size="sm">{label}</Text>
              </Paper>
            </div>
          ))}
        </SimpleGrid>
      </div>
      <SimpleGrid cols={{ base: 1, sm: 2 }}>
        <div>
          <Text fw={600} size="sm" mb="xs">
            Numbers count up (the text is the final value)
          </Text>
          <UnstyledButton onClick={() => setCount((c) => c + 12)}>
            <Paper component="span" display="block" withBorder p="md">
              <Text span display="block" size="sm" c="dimmed">
                Open sites (click to add 12)
              </Text>
              <Text span display="block" fz="h2" fw={650}>
                <Num value={count} animate />
              </Text>
            </Paper>
          </UnstyledButton>
        </div>
        <div>
          <Text fw={600} size="sm" mb="xs">
            Page cross-fade (View Transitions; elsewhere an instant switch)
          </Text>
          <Paper withBorder p="md">
            <Group justify="space-between">
              <Text>{page} page</Text>
              <Button variant="default" onClick={() => transition(() => setPage((p) => (p === "Home" ? "Sites" : "Home")))}>
                Go to {page === "Home" ? "Sites" : "Home"}
              </Button>
            </Group>
          </Paper>
        </div>
      </SimpleGrid>
      <div>
        <Text fw={600} size="sm" mb="xs">
          Loading looks like the content
        </Text>
        <Stack gap="xs" maw={480}>
          <Skeleton height={14} width="40%" />
          <Skeleton height={10} />
          <Skeleton height={10} width="85%" />
        </Stack>
      </div>
      <div>
        <Text fw={600} size="sm" mb="xs">
          Cards that open something lift; buttons press
        </Text>
        <Group>
          <Button>Press me</Button>
          <Button variant="light">Or me</Button>
        </Group>
      </div>
      <div>
        <Group justify="space-between" mb="xs">
          <Text fw={600} size="sm">
            Rows a refetch brings in flash once; &quot;updated&quot; pulses
          </Text>
          <Group gap="xs">
            <Badge key={rows.length} variant="light" className={rows.length > sites.length ? "zm-pulse" : undefined}>
              {rows.length > sites.length ? "Updated just now" : "Up to date"}
            </Badge>
            <Button size="xs" variant="default" onClick={refetch}>
              Refetch (a new row arrives)
            </Button>
          </Group>
        </Group>
        <DataTable caption="Refetched rows" columns={columns} rows={rows} rowKey={(s) => s.code} />
      </div>
    </Stack>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Paper withBorder p="md">
      <Title order={2} size="h4" mb="sm">
        {title}
      </Title>
      {children}
    </Paper>
  );
}

/** `env="test"`: Mantine's test mode (no transitions, no portals) for jsdom, where a menu's enter
 * transition can still be running when a test looks for its items. */
export default function DevUi({ env }: { env?: "test" } = {}) {
  // `?preset=warm` opens on another preset (the design QA suite, #59, walks them all)
  const [preset, setPreset] = useState(() => new URLSearchParams(window.location.search).get("preset") ?? "quartz");
  // `?accent=teal`: the client's default accent (a user's own pick in the appearance menu still wins)
  const [accent] = useState(() => new URLSearchParams(window.location.search).get("accent"));
  const [said, setSaid] = useState("");
  const [mentions, setMentions] = useState([{ id: "design", label: "Design" }]);
  const [tableState, setTableState] = useState("rows");
  const [submitted, setSubmitted] = useState("nothing yet");
  const [motion, setMotion] = useState<MotionLevel>("subtle");
  const [replay, setReplay] = useState(0);
  const onSubmit = async (values: Record<string, unknown>) => setSubmitted(JSON.stringify(values));
  return (
    <ZmProvider client={{ theme: preset, accent }} env={env}>
      <AppFrame clientName="Matrix Retail (preview)" nav={nav} activeKey="sites" user={{ name: "Priya Rao", email: "priya@example.com" }}>
        <PageHeader
          title="/dev/ui"
          description="Every @zm/ui extra and a sample of Mantine inputs. Pick the preset below; switch scheme and accent in the top bar."
        />
        <Stack gap="lg">
          <Section title="Presets (the owner console's picker)">
            <PresetPicker label="Preset for this page" value={preset} onChange={setPreset} />
          </Section>

          <Section title="Status pills">
            <Group gap="xs">
              <StatusPill tone="done" />
              <StatusPill tone="open" />
              <StatusPill tone="queued" />
              <StatusPill tone="closed" />
              <StatusPill tone="warning" />
              <StatusPill tone="open">In Legal</StatusPill>
            </Group>
          </Section>

          <Section title="Notices">
            <Stack gap="sm">
              <Notice tone="error" title="Couldn't load this client.">
                Check the connection, then retry.
              </Notice>
              <Notice tone="warning" title="data_api_off needs a person">
                Dashboard → zm-matrix-retail → Integrations → Data API → off
              </Notice>
            </Stack>
          </Section>

          <Section title="Brand fillers (S3-39): the generated mark's six patterns, and a missing photo">
            <Group gap="sm">
              {Array.from({ length: FILLER_SEEDS }, (_, n) => (
                <Monogram key={n} name="Matrix Retail" seed="matrix-retail" fillerSeed={n} size={48} label={`Pattern ${n + 1}`} />
              ))}
            </Group>
            <Box mt="md" maw={420}>
              <BrandImage src={null} alt="" height={120} />
            </Box>
          </Section>

          <Section title="Invite link (after an invite, in the console and on People)">
            <InviteLink url="https://app.example.com/invite/matrix-retail.Zx3kQ9-sample" expiresAt="2026-12-04T10:00:00Z" emailed />
            <InviteLink url="https://app.example.com/invite/matrix-retail.Zx3kQ9-sample" expiresAt="2026-12-04T10:00:00Z" emailed={false} />
          </Section>

          <Section title="Code to copy (assistant setup, in the console and the client app)">
            <Paper maw={560}>
              <CopyCode label="Copy the Claude Code command">{'claude mcp add --transport http zmatrix https://api.example.com/mcp --header "Authorization: Bearer zmpat_…"'}</CopyCode>
            </Paper>
          </Section>

          <Section title="Message box (beside the workflow canvas)">
            <Paper maw={420}>
              <Composer label="Sample message" placeholder="Describe a change" value={said} onChange={setSaid} mentions={mentions} onMentions={setMentions} busy={false} onSend={() => setSaid("")} />
            </Paper>
          </Section>

          <Section title="Assistant tokens (AI assistants, in the console and the client app)">
            <Stack>
              <Tokens
                tokens={[{ id: "1", name: "Claude on my laptop", created_at: "2026-12-04T10:00:00Z", last_used_at: null }]}
                loading={false}
                failed={false}
                onRetry={() => {}}
                create={() => Promise.resolve({ id: "2", token: "sample-token-not-real" })}
                revoke={() => Promise.resolve()}
                onMade={() => {}}
              />
            </Stack>
          </Section>

          <Section title="Stage tracker">
            <Stack gap="sm">
              <StageTracker stages={stages} label="Stages of MX-0001" />
              <StageTracker stages={stages} compact label="Stages of MX-0001 (compact)" />
            </Stack>
          </Section>

          <Section title="Data table">
            <SegmentedControl
              aria-label="Table state"
              mb="sm"
              value={tableState}
              onChange={setTableState}
              data={["rows", "loading", "empty", "error"]}
            />
            <DataTable
              caption="Sites"
              columns={columns}
              rows={tableState === "rows" ? sites : []}
              rowKey={(s) => s.code}
              onRowClick={() => {}}
              loading={tableState === "loading"}
              error={tableState === "error" ? "Couldn't load sites" : null}
              onRetry={() => setTableState("rows")}
              emptyText="No sites yet"
            />
          </Section>

          <Section title="Sign-in form (AuthCard frames it on /, /login and the console's /login)">
            <Paper maw={400}>
              <SignInForm onSubmit={() => notifyError("Preview only: nothing was sent.")} />
            </Paper>
          </Section>

          <Section title="Numbers">
            <Group gap="xl">
              <Num value={1234567} />
              <Num value={4250000} currency />
              <Num value={98.456} decimals={2} />
              <Num value={null} />
            </Group>
          </Section>

          <Section title="Motion">
            <Group mb="md">
              <SegmentedControl aria-label="Motion level" value={motion} onChange={(v) => setMotion(v as MotionLevel)} data={[...MOTION_LEVELS]} />
              <Button variant="default" onClick={() => setReplay((n) => n + 1)}>
                Play again
              </Button>
            </Group>
            <Text size="sm" c="dimmed" mb="md">
              The app runs at its look's level (subtle unless the look sets another). With the system set to reduce motion, every level shows as none.
            </Text>
            <MotionScope key={`${motion}:${replay}`} level={motion}>
              <MotionDemo />
            </MotionScope>
          </Section>

          <Section title="Forms (@zm/forms): Legal DD checklist, QSR licences, a Legal L3 approval, a person picker, a fit-out (checklist, line items, computed), lease amounts (currency in words) and measures (units)">
            <Stack gap="xl">
              <ZmForm
                schema={sampleDdChecklist}
                layout={sampleDdChecklist["x-zm-layout"] ?? []}
                caseLabel="Site"
                caseData={{ loi_file: { label: "Signed LOI", value: { name: "loi-mx-0001.pdf" } } }}
                onSubmit={onSubmit}
              />
              <ZmForm
                schema={sampleLicences}
                layout={sampleLicences["x-zm-layout"] ?? []}
                caseLabel="Store"
                caseData={{ store_name: { label: "Store name", value: "Indiranagar" } }}
                onSubmit={onSubmit}
              />
              <ZmForm
                schema={sampleApprovalWithTargets}
                approval={{ reasons: sampleRejectReasons }}
                layout={[]}
                caseLabel="Store"
                // as the API sends it: every shown field with its label, filled or not (#92)
                caseData={{
                  store_name: { label: "Store name", value: "Indiranagar" },
                  fssai_no: { label: "FSSAI number", value: "11224999000123" },
                  licence_valid_until: { label: "Valid until", value: "2027-12-31" },
                  fire_noc: { label: "Fire NOC", value: null },
                }}
                onSubmit={onSubmit}
              />
              <ZmForm
                schema={sampleAllocate}
                layout={sampleAllocate["x-zm-layout"] ?? []}
                caseLabel="Site"
                caseData={{
                  store_model: { label: "Store model", value: "Kiosk" },
                  carpet_area: { label: "Carpet area (sq ft)", value: 850 },
                  site_photos: { label: "Site photos", value: null },
                }}
                onSubmit={onSubmit}
                loadPeople={samplePeople}
              />
              <ZmForm schema={sampleFitOut} layout={sampleFitOut["x-zm-layout"] ?? []} caseLabel="Store" onSubmit={onSubmit} />
              <ZmForm
                schema={sampleLease}
                layout={sampleLease["x-zm-layout"] ?? []}
                values={{ monthly_rent: 250000, carpet_area: 1200 }}
                caseLabel="Site"
                // an earlier step's amount, read-only with ₹ (issue 338), and a measure with its unit (issue 339)
                caseData={{ capex_budget: { label: "Capex budget", value: 2500000, type: "currency" }, frontage: { label: "Frontage", value: 40, type: "number", unit: "ft" } }}
                onSubmit={onSubmit}
              />
              <Code block>Submitted: {submitted}</Code>
            </Stack>
          </Section>

          <Section title="Mantine inputs (used directly, styled by the theme)">
            <SimpleGrid cols={{ base: 1, sm: 2 }}>
              <TextInput label="Site name" placeholder="Koramangala 5th Block" required />
              <NumberInput label="Monthly rent" prefix="₹" thousandSeparator="," />
              <Select label="Store model" data={["Flagship", "Express", "Kiosk"]} />
              <Textarea label="Notes" autosize minRows={2} />
              <Radio.Group label="Title clear?" withAsterisk>
                <Group mt="xs">
                  <Radio value="yes" label="Yes" />
                  <Radio value="no" label="No" />
                </Group>
              </Radio.Group>
              <Checkbox label="Fire NOC received" mt="lg" />
            </SimpleGrid>
            <Group mt="md">
              <Button>Approve</Button>
              <Button variant="light">Save draft</Button>
              <Button variant="outline">Send back</Button>
              <Button color="red" variant="light">
                Reject
              </Button>
              <Button variant="subtle">Cancel</Button>
              <Badge>Badge</Badge>
            </Group>
            <Alert mt="md" title="Heads up">
              Alerts and notifications follow the accent too.
            </Alert>
          </Section>
        </Stack>
      </AppFrame>
    </ZmProvider>
  );
}
