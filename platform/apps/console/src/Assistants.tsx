// AI assistants (#181, S3-07): an owner's personal access tokens for `/mcp` (#179) and how to connect
// an assistant with one. A new token is answered once and shown once; the list has names only.
// Assistants that signed in with OAuth (claude.ai, ChatGPT; S3-06) are listed and signed out here too.
import { Button, Code, Group, Modal, Stack, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError, notifyInfo, PageHeader } from "@zm/ui";
import { useState, type FormEvent } from "react";
import { api, must } from "./session";

type OwnerTokenOut = components["schemas"]["OwnerTokenOut"];
type AssistantOut = components["schemas"]["AssistantOut"];

/** `/mcp` on the API, absolute even when VITE_API_BASE_URL is a path (a Vercel `/api` rewrite). */
export const mcpUrl = () => new URL(`${(import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "")}/mcp`, window.location.origin).href;

/** The API's words, else `fallback`: a lost connection's TypeError ("Failed to fetch") is the browser's, not ours (as the Dock). */
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);
const when = (at: string | null) => (at ? new Date(at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "Never");

/** The new token, shown once: read-only, so it can be selected by hand when copying is refused.
 * Keyed by the token, so a second token starts at "Copy token"; focus lands on it. */
function OneTime({ value }: { value: string }) {
  const [copied, setCopied] = useState<boolean | null>(null); // null: not tried; false: refused
  const copy = () => navigator.clipboard?.writeText(value).then(() => setCopied(true), () => setCopied(false)) ?? setCopied(false);
  return (
    <Notice tone="warning" title="Copy this token now: it isn't shown again">
      <Stack gap="xs">
        <Group align="flex-end" wrap="nowrap" gap="xs">
          <TextInput flex={1} readOnly autoFocus label="Token" value={value} onFocus={(e) => e.currentTarget.select()} />
          <Button variant="default" onClick={() => void copy()}>
            {copied ? "Copied" : "Copy token"}
          </Button>
        </Group>
        {copied === false && (
          <Text size="sm" role="alert">
            This browser didn't let us copy. Select the token and copy it yourself.
          </Text>
        )}
      </Stack>
    </Notice>
  );
}

function Steps({ token }: { token: string }) {
  const url = mcpUrl();
  const header = `Authorization: Bearer ${token}`;
  return (
    <Stack gap="xs">
      <Title order={2} size="h4">
        Connect an assistant
      </Title>
      <Text size="sm">Claude Code:</Text>
      <Code block>{`claude mcp add --transport http zmatrix ${url} --header "${header}"`}</Code>
      <Text size="sm">Claude Desktop, as a server in its config (needs Node; the token stays in env, out of process arguments):</Text>
      <Code block>
        {JSON.stringify(
          { mcpServers: { zmatrix: { command: "npx", args: ["mcp-remote", url, "--header", "Authorization:${ZM_TOKEN}"], env: { ZM_TOKEN: `Bearer ${token}` } } } },
          null,
          2,
        )}
      </Code>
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
  const [name, setName] = useState("");
  const [made, setMade] = useState<{ id: string; token: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<OwnerTokenOut | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const refresh = () => queries.invalidateQueries({ queryKey: ["owner-tokens"] });

  async function create(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const body = await must(api.POST("/owner/tokens", { body: { name } }));
      setMade({ id: body.id, token: body.token });
      setName("");
      await refresh();
    } catch (error) {
      notifyError(reason(error, "Couldn't create the token."));
    } finally {
      setBusy(false);
    }
  }

  /** After the owner confirms: one request per token (its button is busy meanwhile). */
  async function revoke(t: OwnerTokenOut) {
    setConfirming(null);
    setRevoking(t.id);
    try {
      // a 204 has no body, so not `must` (it reads a missing body as a failure); a lost
      // connection still throws, into the catch
      const { error } = await api.DELETE("/owner/tokens/{token_id}", { params: { path: { token_id: t.id } } });
      if (error) throw new Error(error.detail ?? "Request failed");
      notifyInfo("Token revoked", `Assistants using ${t.name} are signed out.`);
      if (made?.id === t.id) setMade(null); // its panel and steps would show a dead token
      await refresh();
    } catch (error) {
      notifyError(reason(error, "Couldn't revoke the token."));
    } finally {
      setRevoking(null);
    }
  }

  return (
    <Stack gap="lg">
      <PageHeader title="AI assistants" description="Let Claude or another assistant edit your clients' drafts, with a personal access token." />
      <form onSubmit={(e) => void create(e)}>
        <Group align="flex-end" gap="xs">
          <TextInput required label="Token name" description="What it's for, e.g. Claude Code" value={name} onChange={(e) => setName(e.currentTarget.value)} />
          <Button type="submit" loading={busy} disabled={!name.trim()}>
            Create token
          </Button>
        </Group>
      </form>
      {made && <OneTime key={made.id} value={made.token} />}
      <DataTable
        caption="Your tokens"
        columns={[
          { key: "name", header: "Name", sortValue: (t) => t.name },
          { key: "created_at", header: "Created", render: (t) => when(t.created_at), sortValue: (t) => t.created_at },
          { key: "last_used_at", header: "Last used", render: (t) => when(t.last_used_at), sortValue: (t) => t.last_used_at ?? "" },
          {
            key: "revoke",
            header: "Actions",
            align: "right",
            render: (t) => (
              <Button
                variant="default"
                size="compact-sm"
                aria-label={`Revoke ${t.name}`}
                loading={revoking === t.id}
                disabled={revoking !== null}
                onClick={() => setConfirming(t)}
              >
                Revoke
              </Button>
            ),
          },
        ]}
        rows={tokens.data ?? []}
        rowKey={(t) => t.id}
        loading={tokens.isLoading}
        error={tokens.isError ? "Couldn't load your tokens." : null}
        onRetry={() => void tokens.refetch()}
        emptyText="No tokens yet."
      />
      <SignedInAssistants />
      <Steps token={made?.token ?? "zmpat_…"} />
      <Modal opened={confirming !== null} onClose={() => setConfirming(null)} title={`Revoke ${confirming?.name ?? "token"}?`}>
        <Stack gap="md">
          <Text size="sm">Assistants using this token stop working at once. To connect them again you make a new token.</Text>
          <Group justify="flex-end" gap="xs">
            <Button variant="default" onClick={() => setConfirming(null)}>
              Keep it
            </Button>
            <Button onClick={() => confirming && void revoke(confirming)}>
              Revoke
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}
