// What assistants proposed over MCP and an owner decides (#559): new clients (on Clients) and a client's people (on its
// page). Until the owner confirms, a proposal is only a row here: no client is set up, no one has an account or an email.
import { Button, Code, Group, Modal, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, InviteLink, notifyError, notifyInfo, timeText } from "@zm/ui";
import { useState } from "react";
import { useNavigate } from "react-router";
import { onWeb } from "./Preview";
import { api, must } from "./session";

type ClientProposal = components["schemas"]["ClientProposal"];
type PersonProposal = components["schemas"]["PersonProposal"];
type InviteOut = components["schemas"]["InviteOut"];
type Problem = components["schemas"]["Problem"];

const LOST = "Can't reach Z-Matrix right now. Check your connection and try again.";
const by = (p: { via: string; proposed_by: string; created_at: string }) => `${p.via}, for ${p.proposed_by}, ${timeText(p.created_at)}`;
/** The API's words with each field's own, e.g. a level the published release doesn't have. */
const said = (e: Problem | undefined, fallback: string) => [e?.detail ?? fallback, ...(e?.errors ?? []).map((x) => x.message)].join(". ");

export function ProposedClients() {
  const navigate = useNavigate();
  const queries = useQueryClient();
  const key = ["client-proposals"];
  const found = useQuery({ queryKey: key, queryFn: () => must(api.GET("/owner/client-proposals")) });
  const [busy, setBusy] = useState<string | null>(null);

  async function dismiss(p: ClientProposal) {
    setBusy(p.id);
    try {
      const { error } = await api.DELETE("/owner/client-proposals/{proposal_id}", { params: { path: { proposal_id: p.id } } });
      if (error) notifyError(said(error, "Couldn't dismiss the proposal."));
    } catch {
      notifyError(LOST);
    } finally {
      setBusy(null);
      await queries.invalidateQueries({ queryKey: key }); // decided elsewhere, too: it leaves the list
    }
  }

  if (found.isPending || found.data?.length === 0) return null;
  return (
    <Stack gap="sm" mb="xl">
      <Title order={2} size="h3">
        Proposed clients
      </Title>
      <Text size="sm">An assistant proposed these. Nothing is set up until you review and create one.</Text>
      <DataTable
        caption="Proposed clients"
        rows={found.data ?? []}
        rowKey={(p) => p.id}
        error={found.isError ? "Couldn't load the proposed clients." : null}
        onRetry={() => void found.refetch()}
        columns={[
          { key: "name", header: "Name" },
          { key: "workspace_code", header: "Workspace code", render: (p) => <Code>{p.workspace_code}</Code> },
          { key: "template_key", header: "Template" },
          { key: "via", header: "Proposed by", render: by },
          {
            key: "decide",
            header: "Actions",
            align: "right",
            render: (p) => (
              <Group gap="xs" justify="flex-end" wrap="nowrap">
                <Button variant="default" size="compact-sm" aria-label={`Dismiss ${p.name}`} loading={busy === p.id} onClick={() => void dismiss(p)}>
                  Dismiss
                </Button>
                <Button size="compact-sm" aria-label={`Review ${p.name}`} onClick={() => navigate(`/clients/new?proposal=${p.id}`)}>
                  Review
                </Button>
              </Group>
            ),
          },
        ]}
      />
    </Stack>
  );
}

const level = (m: PersonProposal["memberships"][number]) =>
  `${m.department} L${m.level}${m.region ? ` · ${m.region}` : ""}${m.scope === "own" ? "" : m.scope === "all" ? ", sees all cases" : ", sees the department's cases"}`;

export function ProposedPeople({ clientId, stage }: { clientId: string; stage: components["schemas"]["ClientOut"]["stage"] }) {
  const queries = useQueryClient();
  const key = ["people-proposals", clientId];
  const found = useQuery({
    queryKey: key,
    queryFn: () => must(api.GET("/owner/clients/{client_id}/people-proposals", { params: { path: { client_id: clientId } } })),
  });
  const [busy, setBusy] = useState<string | null>(null);
  const [added, setAdded] = useState<InviteOut | null>(null);

  async function decide(p: PersonProposal, confirm: boolean) {
    const path = { params: { path: { client_id: clientId, proposal_id: p.id } } };
    setBusy(p.id);
    try {
      if (confirm) {
        const { data, error } = await api.POST("/owner/clients/{client_id}/people-proposals/{proposal_id}/confirm", path);
        if (!data) return notifyError(said(error, "Couldn't add the person."));
        if (data.invite_path) setAdded(data);
        else if (data.rehearsal) notifyInfo("Test user added", `${p.name} signs in with the test password.`);
        else notifyInfo("Person added", `${p.name} has an account already.`); // an earlier try made it
        void queries.invalidateQueries({ queryKey: ["rehearsal-members", clientId] });
        void queries.invalidateQueries({ queryKey: ["mail", clientId] }); // the invite may be listed as unsent now
      } else {
        const { error } = await api.DELETE("/owner/clients/{client_id}/people-proposals/{proposal_id}", path);
        if (error) notifyError(said(error, "Couldn't dismiss the proposal."));
      }
    } catch {
      notifyError(LOST);
    } finally {
      setBusy(null);
      await queries.invalidateQueries({ queryKey: key });
    }
  }

  // the link outlives the list: it is shown once, also when the last person was confirmed
  const link = (
    <Modal opened={added !== null} onClose={() => setAdded(null)} title={`${added?.name ?? "Person"} is invited`}>
      {added?.invite_path && added.invite_expires_at && (
        <Stack>
          <InviteLink url={onWeb(added.invite_path)} expiresAt={added.invite_expires_at} emailed={added.emailed} />
          <Group justify="flex-end">
            <Button onClick={() => setAdded(null)}>Done</Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
  if (found.isPending || found.data?.length === 0) return link;
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Proposed people
      </Title>
      <Text size="sm">
        An assistant proposed them. Nobody has an account or gets an email until you add them.{" "}
        {stage === "live"
          ? "Adding someone sends their invite."
          : "While the client rehearses, adding someone makes a test user, and Release removes test users: leave real people here until it is live."}
      </Text>
      <DataTable
        caption="Proposed people"
        rows={found.data ?? []}
        rowKey={(p) => p.id}
        error={found.isError ? "Couldn't load the proposed people." : null}
        onRetry={() => void found.refetch()}
        columns={[
          { key: "name", header: "Name" },
          { key: "email", header: "Email" },
          { key: "memberships", header: "Department and level", render: (p) => p.memberships.map(level).join("; ") },
          { key: "roles", header: "Role", render: (p) => p.roles.join(", ") || "—" },
          { key: "via", header: "Proposed by", render: by },
          {
            key: "decide",
            header: "Actions",
            align: "right",
            render: (p) => (
              <Group gap="xs" justify="flex-end" wrap="nowrap">
                <Button variant="default" size="compact-sm" aria-label={`Dismiss ${p.name}`} disabled={busy !== null} onClick={() => void decide(p, false)}>
                  Dismiss
                </Button>
                <Button size="compact-sm" aria-label={`${stage === "live" ? "Add and invite" : "Add as test user"} ${p.name}`} loading={busy === p.id} disabled={busy !== null || stage === "releasing"} onClick={() => void decide(p, true)}>
                  {stage === "live" ? "Add and invite" : "Add as test user"}
                </Button>
              </Group>
            ),
          },
        ]}
      />
      {link}
    </Stack>
  );
}
