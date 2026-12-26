// Missing details (#424): what a newer release requires of a moved site that no step ahead of it asks. The request's page
// (`/app/missing-details/:id`, from the inbox or the bell) shows its step's live form cut down to those fields, every one
// required. On Needs attention the client admin sees the requests nobody can fill in and those open more than five working
// days, with Fill in (the same page), Give to a person and Waive for this site.
import { Alert, Anchor, Button, Group, Modal, Select, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { fileApi, peopleLoader, uniqueChecker } from "@zm/blocks";
import { ZmForm, type FormSchema, type ZmFormProps } from "@zm/forms";
import { notifyError, notifyInfo, PageHeader, StatusPill, TONE_COLORS } from "@zm/ui";
import { useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { must } from "./People";
import { api } from "./session";

type Request = components["schemas"]["MissingDetailsOut"];
type Listed = components["schemas"]["MissingDetailsAttention"];

export const MISSING = ["app", "admin", "attention", "missing-details"];

const fieldList = (r: Request) => r.fields.map((f) => f.label).join(", ");

/** `/app/missing-details/:id`: fill a request in. */
export default function MissingDetailsPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const queries = useQueryClient();
  const found = useQuery({
    queryKey: ["app", "missing-details", id],
    queryFn: () => must(api.GET("/app/missing-details/{md_id}", { params: { path: { md_id: id } } })),
  });
  const files = useMemo(() => fileApi(api, { missing_details: id }), [id]);
  const checkUnique = useMemo(() => uniqueChecker(api, { missing_details: id }), [id]);
  const loadPeople = useMemo(() => peopleLoader(api, { missing_details: id }), [id]);
  if (found.isPending) return null;
  if (found.isError) return <Alert title="These details aren't asked of you.">They may have been filled in already, or given to someone else.</Alert>;
  const r = found.data;
  const submit: ZmFormProps["onSubmit"] = async (values) => {
    const { error, response } = await api.POST("/app/missing-details/{md_id}", { params: { path: { md_id: id } }, body: { values } });
    if (response.status === 422 && error?.errors) return error.errors;
    if (!response.ok) {
      notifyError(error?.detail ?? "Couldn't save the details.");
      return;
    }
    notifyInfo("Details saved", `${r.case_code} has them now.`);
    await queries.invalidateQueries({ queryKey: ["app"] });
    navigate(`/app/cases/${encodeURIComponent(r.case_code)}`);
  };
  return (
    <Stack maw={760}>
      <PageHeader
        title={`Missing details · ${[r.case_code, r.business_code].filter(Boolean).join(" · ")}`}
        description={`Release v${r.release_version} needs ${fieldList(r)} for this site. Its ${r.step_name} step is behind it, so it is asked here.`}
      />
      <Group gap="xs">
        <StatusPill tone="warning">Missing details</StatusPill>
        <Anchor component={Link} to={`/app/cases/${encodeURIComponent(r.case_code)}`} size="sm">
          Open {r.case_code}
        </Anchor>
      </Group>
      {r.status === "open" ? (
        <ZmForm key={r.id} schema={r.form.schema as FormSchema} layout={r.form.layout as ZmFormProps["layout"]} values={r.prefill} given={r.given} onSubmit={submit} files={files} loadPeople={loadPeople} checkUnique={checkUnique} submitLabel="Save details" />
      ) : (
        <Alert title={r.status === "done" ? "Already filled in" : "Waived for this site"}>{r.reason ?? "Nothing more is needed here."}</Alert>
      )}
    </Stack>
  );
}

/** Give or waive one request; the list refreshes after. */
function Act({ request, kind }: { request: Request; kind: "give" | "waive" }) {
  const queries = useQueryClient();
  const [open, setOpen] = useState(false);
  const [to, setTo] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | undefined>();
  const people = useQuery({
    queryKey: ["people", "active"],
    queryFn: () => must(api.GET("/app/admin/users", { params: { query: { status: "active" } } })),
    enabled: open && kind === "give",
  });
  const send = async () => {
    setBusy(true);
    setFailed(undefined);
    try {
      const path = { params: { path: { md_id: request.id } } };
      const { error, response } =
        kind === "give"
          ? await api.POST("/app/missing-details/{md_id}/give", { ...path, body: { user_id: to ?? "" } })
          : await api.POST("/app/missing-details/{md_id}/waive", { ...path, body: { reason: reason.trim() } });
      if (!response.ok) {
        setFailed(error?.errors?.map((e) => e.message).join(" ") || error?.detail || "Couldn't do it.");
        return;
      }
      await queries.invalidateQueries({ queryKey: MISSING });
      notifyInfo(kind === "give" ? "Given" : "Waived", `${request.case_code}: ${fieldList(request)}`);
      setOpen(false);
    } finally {
      setBusy(false);
    }
  };
  const label = kind === "give" ? "Give to a person" : "Waive for this site";
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpen(true)} aria-label={`${label}: ${request.case_code}`}>
        {kind === "give" ? "Give" : "Waive"}
      </Button>
      <Modal opened={open} onClose={() => setOpen(false)} title={`${label}: ${request.case_code}`}>
        <Stack>
          <Text size="sm">{fieldList(request)}</Text>
          {kind === "give" ? (
            <Select label="Person" placeholder="Pick someone active" searchable data={(people.data ?? []).map((p) => ({ value: p.id, label: p.name }))} value={to} onChange={setTo} />
          ) : (
            <Textarea label="Reason" description="Shown on the site" value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
          )}
          {failed && (
            <Text size="sm" c={TONE_COLORS.error} role="alert">
              {failed}
            </Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOpen(false)}>
              Cancel
            </Button>
            <Button disabled={kind === "give" ? !to : !reason.trim()} loading={busy} onClick={() => void send()}>
              {kind === "give" ? "Give" : "Waive"}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

const why = (l: Listed) => (l.why === "nobody" ? "Nobody can fill them in" : `Open ${l.working_days} working days`);

/** Needs attention: the requests nobody can fill in, then the late ones. */
export function MissingDetails() {
  const found = useQuery({ queryKey: MISSING, queryFn: () => must(api.GET("/app/admin/attention/missing-details")) });
  const listed = found.data ?? [];
  return (
    <Stack gap="sm">
      <Title order={2} size="h4">
        Missing details
      </Title>
      {found.isError ? (
        <Group gap="xs">
          <Text size="sm">Couldn't load the missing details.</Text>
          <Button variant="default" size="compact-sm" onClick={() => void found.refetch()}>
            Retry
          </Button>
        </Group>
      ) : found.isPending ? null : listed.length === 0 ? (
        <Text size="sm" c="dimmed">
          No missing details are stuck.
        </Text>
      ) : (
        <Stack gap="xs" component="ul" aria-label="Missing details" style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {listed.map((l) => (
            <li key={l.request.id}>
              <Group justify="space-between" wrap="nowrap" gap="sm">
                <Stack gap={0}>
                  <Text size="sm" fw={600}>
                    <Anchor component={Link} to={`/app/cases/${encodeURIComponent(l.request.case_code)}`} size="sm">
                      {l.request.case_code}
                    </Anchor>{" "}
                    {l.request.business_code && (
                      <Text span size="xs" c="dimmed" fw={400}>
                        {l.request.business_code}{" "}
                      </Text>
                    )}
                    {fieldList(l.request)}
                  </Text>
                  <Text size="xs" c="dimmed">
                    {why(l)} · {l.request.step_name}
                    {l.request.asked ? ` · asked of ${l.request.asked}` : ""}
                  </Text>
                </Stack>
                <Group gap="xs" wrap="nowrap">
                  <Button component={Link} to={`/app/missing-details/${l.request.id}`} variant="default" size="compact-sm" aria-label={`Fill in: ${l.request.case_code}`}>
                    Fill in
                  </Button>
                  <Act request={l.request} kind="give" />
                  <Act request={l.request} kind="waive" />
                </Group>
              </Group>
            </li>
          ))}
        </Stack>
      )}
    </Stack>
  );
}
