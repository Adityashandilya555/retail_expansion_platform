// Change requests (#46, S2-24b): every client's requests in one queue, filtered by status and client,
// and one request's review: the flow drawn with what it changes, its versioning-impact dry run, Reject
// with a note the client admin sees, Put in the draft (a flow the client admin drew) or Edit with
// assistant (the client's dock, linked to the request), and Approve once its edits are in the draft.
// The next publish ships approved ones (S2-09).
import { Button, Group, List, Loader, NativeSelect, Paper, ScrollArea, SegmentedControl, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import type { View } from "@zm/blocks/canvas";
import { DataTable, Notice, notifyError, notifyInfo, PageHeader, StatusPill, Workbench, type StatusTone } from "@zm/ui";
import { lazy, Suspense, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { api, must } from "./session";

// React Flow: loaded with a request, not with the console
const FlowView = lazy(() => import("@zm/blocks/canvas").then((m) => ({ default: m.FlowView })));
const Changes = lazy(() => import("@zm/blocks/canvas").then((m) => ({ default: m.Changes })));

type ReviewOut = components["schemas"]["ReviewOut"];
type Status = ReviewOut["status"];

// as the client app shows them (apps/web ChangeRequests.tsx)
export const REQUEST_STATUS: Record<Status, [StatusTone, string]> = {
  submitted: ["queued", "Submitted"],
  in_review: ["open", "In review"],
  approved: ["done", "Approved"],
  rejected: ["closed", "Rejected"],
  shipped: ["done", "Shipped"],
};
const OPEN: Status[] = ["submitted", "in_review"];

function Pill({ status }: { status: Status }) {
  const [tone, label] = REQUEST_STATUS[status];
  return <StatusPill tone={tone}>{label}</StatusPill>;
}

export function ReviewQueue() {
  const navigate = useNavigate();
  const [status, setStatus] = useState<Status | "">("");
  const [client, setClient] = useState("");
  const clients = useQuery({ queryKey: ["clients"], queryFn: () => must(api.GET("/owner/clients")) });
  const query = { ...(status ? { status } : {}), ...(client ? { client_id: client } : {}) };
  const requests = useQuery({
    queryKey: ["change-requests", status, client],
    queryFn: () => must(api.GET("/owner/change-requests", { params: { query } })),
  });

  return (
    <Stack gap="lg">
      <PageHeader title="Change requests" description="What client admins asked for. Put one in the draft, approve it, then publish." />
      <Group>
        <NativeSelect
          label="Status"
          value={status}
          onChange={(e) => setStatus(e.currentTarget.value as Status | "")}
          data={[{ value: "", label: "All" }, ...Object.entries(REQUEST_STATUS).map(([value, [, label]]) => ({ value, label }))]}
        />
        <NativeSelect
          label="Client"
          value={client}
          onChange={(e) => setClient(e.currentTarget.value)}
          data={[{ value: "", label: "All clients" }, ...(clients.data ?? []).map((c) => ({ value: c.id, label: c.name }))]}
        />
      </Group>
      <DataTable<ReviewOut>
        caption="Change requests"
        rows={requests.data ?? []}
        rowKey={(r) => r.id}
        loading={requests.isPending}
        error={requests.isError ? "Couldn't load the change requests." : null}
        onRetry={() => void requests.refetch()}
        onRowClick={(r) => navigate(`/change-requests/${r.id}`)}
        emptyText="No change requests"
        columns={[
          { key: "summary", header: "Request", render: (r) => r.summary },
          { key: "client_name", header: "Client" },
          { key: "status", header: "Status", render: (r) => <Pill status={r.status} /> },
          { key: "created_at", header: "Sent", render: (r) => new Date(r.created_at).toLocaleString() },
        ]}
      />
    </Stack>
  );
}

const REVIEW_TOP = 182; // px above the canvas: the console's header, the request's name and who asked

export function ReviewPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const queries = useQueryClient();
  const path = { params: { path: { change_request_id: id } } };
  const review = useQuery({ queryKey: ["review", id], queryFn: () => must(api.GET("/owner/change-requests/{change_request_id}", path)) });
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState<View>({ level: "stages" });
  const [shows, setShows] = useState("requested");

  if (review.isPending) return <Loader aria-label="Loading the change request" />;
  if (!review.data) {
    return (
      <Notice tone="error" title="Couldn't load this change request.">
        <Button mt="sm" variant="default" onClick={() => void review.refetch()}>
          Retry
        </Button>
      </Notice>
    );
  }
  const r = review.data;
  const open = OPEN.includes(r.status);
  const flow = r.kind === "change_flow"; // drawn by the client admin: it goes in the draft as it is
  const applied = r.linked_changes > 0;
  // the others are drawn on the draft: once they're in it there is nothing left to mark
  const after = flow || !applied ? r.after : null;
  const version = flow ? `v${String((r.payload as { base_version?: unknown }).base_version)}` : "Draft";
  const doc = (shows === "requested" && after) || r.before;

  async function act(what: "apply" | "approve" | "reject") {
    setBusy(true);
    try {
      const at = "/owner/change-requests/{change_request_id}";
      const decided =
        what === "apply"
          ? await must(api.POST(`${at}/apply`, path))
          : what === "reject"
            ? await must(api.POST(`${at}/reject`, { ...path, body: { note: note.trim() } }))
            : await must(api.POST(`${at}/approve`, { ...path, body: { note: note.trim() || null } }));
      if (what === "apply") {
        notifyInfo("In the draft", "Approve it here, then publish on the client's page.");
      } else {
        notifyInfo(what === "reject" ? "Request rejected" : "Request approved", what === "reject" ? "The client admin sees your note." : "Publish to ship it to the client.");
        setNote("");
      }
      // the answer has no drawing, which a decision doesn't change; the draft's edits are read again
      queries.setQueryData(["review", id], { ...r, ...decided, ...(what === "apply" && { linked_changes: 1 }) });
      void queries.invalidateQueries({ queryKey: ["change-requests"] });
      void queries.invalidateQueries({ queryKey: ["review", id] });
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : "Couldn't save that. Try again.");
    } finally {
      setBusy(false);
    }
  }

  const said = (
    <Stack gap="lg" py="md">
      <Stack gap={4}>
        <Title order={2} size="h5">
          From the client admin
        </Title>
        <Text size="sm">{r.note ?? "No note."}</Text>
        {r.review_note && <Text size="sm">Your note: {r.review_note}</Text>}
        {r.status === "approved" && <Text size="sm">The next publish ships it.</Text>}
        {r.status === "shipped" && r.shipped_in_version !== null && <Text size="sm">Shipped in v{r.shipped_in_version}.</Text>}
      </Stack>
      {r.before && after && (
        <Suspense>
          <Changes before={r.before} after={after} since="asked for" view={view} onView={(v) => (setShows("requested"), setView(v))} />
        </Suspense>
      )}
      {open && (
        <Stack gap="xs">
          <Title order={2} size="h5">
            {applied ? "In the draft" : "If you accept it"}
          </Title>
          {applied && <Text size="sm">{`${r.linked_changes} ${r.linked_changes === 1 ? "edit in the draft is" : "edits in the draft are"} linked to it.`}</Text>}
          {r.impact && r.impact.notes.length > 0 && (
            <List size="sm" aria-label="What it does">
              {r.impact.notes.map((n) => (
                <List.Item key={n}>{n}</List.Item>
              ))}
            </List>
          )}
          {r.impact && r.impact.problems.length > 0 && (
            <Notice tone="error" title="The draft wouldn't publish with it">
              <List size="sm" aria-label="Problems">
                {r.impact.problems.map((p) => (
                  <List.Item key={`${p.path} ${p.message}`}>{p.path ? `${p.path}: ${p.message}` : p.message}</List.Item>
                ))}
              </List>
            </Notice>
          )}
          {r.impact?.problems.length === 0 && <Text size="sm">No versioning problems: the draft would still publish.</Text>}
          {!r.impact && !applied && <Text size="sm">The client has no draft yet, so there is nothing to check against.</Text>}
        </Stack>
      )}
    </Stack>
  );
  const edit = (
    <Button variant="default" onClick={() => navigate(`/clients/${r.client_id}?apply=${r.id}`)}>
      Edit with assistant
    </Button>
  );
  const decision = open && (
    <Stack gap="xs" p="md" style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
      <Textarea label="Note for the client admin" description="Needed to reject it" value={note} onChange={(e) => setNote(e.currentTarget.value)} autosize minRows={2} maxRows={6} maxLength={2000} />
      {flow && !applied ? (
        <Button loading={busy} disabled={r.impact?.problems.length !== 0} onClick={() => void act("apply")}>
          Put in the draft
        </Button>
      ) : (
        <>
          <Button loading={busy} disabled={r.status !== "in_review" || !applied} onClick={() => void act("approve")}>
            Approve
          </Button>
          {!applied && <Text size="sm">Apply it with the assistant first: no edit in the draft is linked to it yet.</Text>}
        </>
      )}
      <Group grow gap="xs">
        {edit}
        <Button variant="default" disabled={!note.trim()} loading={busy} onClick={() => void act("reject")}>
          Reject
        </Button>
      </Group>
    </Stack>
  );

  return (
    <Stack gap="sm">
      <PageHeader
        title={flow ? "Workflow change" : r.summary} // its changes are listed beside the canvas
        description={`${r.client_name}, sent ${new Date(r.created_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`}
        actions={<Pill status={r.status} />}
        onBack={() => navigate("/change-requests")}
        backLabel="Back to change requests"
      />
      {r.before && doc ? (
        <Workbench
          top={REVIEW_TOP}
          sideLabel="Request"
          side={
            <>
              <ScrollArea flex={1} mih={160} type="auto" scrollbars="y" px="md" viewportProps={{ tabIndex: 0, role: "region", "aria-label": "About the request" }}>
                {said}
              </ScrollArea>
              {decision}
            </>
          }
        >
          <Suspense fallback={<Loader m="xl" aria-label="Loading the canvas" />}>
            <FlowView
              doc={doc}
              against={doc === after ? r.before : undefined}
              file={`${r.client_slug}-${doc === after ? "requested" : version.toLowerCase()}-workflow.json`}
              view={view}
              onView={setView}
              tools={
                after && (
                  <Paper withBorder radius="md" p={3} shadow="xs">
                    <SegmentedControl
                      size="xs"
                      aria-label="Show"
                      value={shows}
                      onChange={(v) => (setShows(v), setView({ level: view.level }))}
                      data={[
                        { value: "before", label: version },
                        { value: "requested", label: "Requested" },
                      ]}
                    />
                  </Paper>
                )
              }
            />
          </Suspense>
        </Workbench>
      ) : (
        <Paper withBorder radius="lg" maw={640}>
          <Stack gap={0} px="md">
            {said}
          </Stack>
          {decision}
        </Paper>
      )}
    </Stack>
  );
}
