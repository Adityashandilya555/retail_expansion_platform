// AI assistants (#181, S3-07): an owner's personal access tokens for `/mcp` (#179) and how to connect
// an assistant with one. A new token is answered once and shown once; the list has names only.
// Assistants that signed in with OAuth (claude.ai, ChatGPT; S3-06) are listed and signed out here too.
import { Button, Group, Modal, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { CopyCode, DataTable, notifyError, notifyInfo, PageHeader, timeText, Tokens } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type AssistantOut = components["schemas"]["AssistantOut"];

/** `/mcp` on the API, absolute even when VITE_API_BASE_URL is a path (a Vercel `/api` rewrite). */
export const mcpUrl = () => new URL(`${(import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "")}/mcp`, window.location.origin).href;

/** The API's words, else `fallback`: a lost connection's TypeError ("Failed to fetch") is the browser's, not ours (as the Dock). */
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);
const when = (at: string | null) => (at ? timeText(at) : "Never");

function Steps({ token }: { token: string }) {
  const url = mcpUrl();
  const header = `Authorization: Bearer ${token}`;
  return (
    <Stack gap="xs">
      <Title order={2} size="h4">
        Connect an assistant
      </Title>
      <Text size="sm">Claude Code:</Text>
      <CopyCode label="Copy the Claude Code command">{`claude mcp add --transport http zmatrix ${url} --header "${header}"`}</CopyCode>
      <Text size="sm">Claude Desktop, as a server in its config (needs Node; the token stays in env, out of process arguments):</Text>
      <CopyCode label="Copy the Claude Desktop config">
        {JSON.stringify(
          { mcpServers: { zmatrix: { command: "npx", args: ["mcp-remote", url, "--header", "Authorization:${ZM_TOKEN}"], env: { ZM_TOKEN: `Bearer ${token}` } } } },
          null,
          2,
        )}
      </CopyCode>
      <Text size="sm">
        claude.ai (Settings, Connectors, Add custom connector) and ChatGPT (a connector in developer mode): give the URL above, without a token. They send you here to
        sign in and allow them; they then show up under Signed-in assistants.
      </Text>
      <Text size="sm">The assistant edits a client's draft only; a person still previews and publishes here.</Text>
    </Stack>
  );
}

/** Assistants an owner allowed through an OAuth sign-in; Sign out ends their access at once. */
function SignedInAssistants() {
  const queries = useQueryClient();
  const assistants = useQuery({ queryKey: ["owner-assistants"], queryFn: () => must(api.GET("/owner/assistants")) });
  const [confirming, setConfirming] = useState<AssistantOut | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  async function signOut(a: AssistantOut) {
    setConfirming(null);
    setBusy(a.id);
    try {
      const { error } = await api.DELETE("/owner/assistants/{grant_id}", { params: { path: { grant_id: a.id } } });
      if (error) throw new Error(error.detail ?? "Request failed");
      notifyInfo("Assistant signed out", `${a.name} can't reach your clients until you allow it again.`);
      await queries.invalidateQueries({ queryKey: ["owner-assistants"] });
    } catch (error) {
      notifyError(reason(error, "Couldn't sign the assistant out."));
    } finally {
      setBusy(null);
    }
  }

  return (
    <>
      <DataTable
        caption="Signed-in assistants"
        columns={[
          { key: "name", header: "Name", sortValue: (a) => a.name },
          { key: "redirect_hosts", header: "Returns to", render: (a) => a.redirect_hosts.join(", ") },
          { key: "created_at", header: "Allowed", render: (a) => when(a.created_at), sortValue: (a) => a.created_at },
          { key: "last_used_at", header: "Last used", render: (a) => when(a.last_used_at), sortValue: (a) => a.last_used_at ?? "" },
          {
            key: "sign_out",
            header: "Actions",
            align: "right",
            render: (a) => (
              <Button variant="default" size="compact-sm" aria-label={`Sign out ${a.name}`} loading={busy === a.id} disabled={busy !== null} onClick={() => setConfirming(a)}>
                Sign out
              </Button>
            ),
          },
        ]}
        rows={assistants.data ?? []}
        rowKey={(a) => a.id}
        loading={assistants.isLoading}
        error={assistants.isError ? "Couldn't load your assistants." : null}
        onRetry={() => void assistants.refetch()}
        emptyText="No assistant has signed in."
      />
      <Modal opened={confirming !== null} onClose={() => setConfirming(null)} title={`Sign out ${confirming?.name ?? "assistant"}?`}>
        <Stack gap="md">
          <Text size="sm">It stops working at once. To connect it again, add it in the assistant and allow it here.</Text>
          <Group justify="flex-end" gap="xs">
            <Button variant="default" onClick={() => setConfirming(null)}>
              Keep it
            </Button>
            <Button onClick={() => confirming && void signOut(confirming)}>Sign out</Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

export function AssistantsPage() {
  const queries = useQueryClient();
  const tokens = useQuery({ queryKey: ["owner-tokens"], queryFn: () => must(api.GET("/owner/tokens")) });
  const [token, setToken] = useState<string | null>(null);
  const refresh = () => queries.invalidateQueries({ queryKey: ["owner-tokens"] });

  return (
    <Stack gap="lg">
      <PageHeader title="AI assistants" description="Let Claude or another assistant edit your clients' drafts, with a personal access token." />
      <Tokens
        tokens={tokens.data ?? []}
        loading={tokens.isLoading}
        failed={tokens.isError}
        onRetry={() => void tokens.refetch()}
        create={async (name) => {
          const made = await must(api.POST("/owner/tokens", { body: { name } }));
          await refresh();
          return made;
        }}
        revoke={async (id) => {
          // a 204 has no body, so not `must` (it reads a missing body as a failure)
          const { error } = await api.DELETE("/owner/tokens/{token_id}", { params: { path: { token_id: id } } });
          if (error) throw new Error(error.detail ?? "Request failed");
          await refresh();
        }}
        onMade={setToken}
      />
      <SignedInAssistants />
      <Steps token={token ?? "zmpat_…"} />
    </Stack>
  );
}
