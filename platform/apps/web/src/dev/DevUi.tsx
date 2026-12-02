// /dev/ui (dev server only, never in production builds): every @zm/ui extra, @zm/forms on real compiled forms
// and a sample of Mantine inputs, with the live preset cards as the preset switcher; the top bar's appearance menu
// switches scheme and accent.
import {
  Alert,
  Badge,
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
  Stack,
  TextInput,
  Textarea,
  Title,
} from "@mantine/core";
import { ZmForm } from "@zm/forms";
import { sampleAllocate, sampleApprovalWithTargets, sampleDdChecklist, sampleFitOut, sampleLicences, samplePeople, sampleRejectReasons } from "@zm/forms/samples";
import {
  AppFrame,
  DataTable,
  InviteLink,
  Notice,
  notifyError,
  Num,
  PageHeader,
  PresetPicker,
  SignInForm,
  StageTracker,
  StatusPill,
  ZmProvider,
} from "@zm/ui";
import { sampleColumns as columns, sampleNav as nav, sampleSites as sites, sampleStages as stages } from "@zm/ui/samples";
import { useState, type ReactNode } from "react";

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

export default function DevUi() {
  // `?preset=warm` opens on another preset (the design QA suite, #59, walks them all)
  const [preset, setPreset] = useState(() => new URLSearchParams(window.location.search).get("preset") ?? "quartz");
  // `?accent=teal`: the client's default accent (a user's own pick in the appearance menu still wins)
  const [accent] = useState(() => new URLSearchParams(window.location.search).get("accent"));
  const [tableState, setTableState] = useState("rows");
  const [submitted, setSubmitted] = useState("nothing yet");
  const onSubmit = async (values: Record<string, unknown>) => setSubmitted(JSON.stringify(values));
  return (
    <ZmProvider client={{ theme: preset, accent }}>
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

          <Section title="Invite link (after an invite, in the console and on People)">
            <InviteLink url="https://app.example.com/invite/matrix-retail.Zx3kQ9-sample" expiresAt="2026-12-04T10:00:00Z" />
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

          <Section title="Forms (@zm/forms): Legal DD checklist, QSR licences, a Legal L3 approval, a person picker, a fit-out (checklist, line items, computed)">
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
