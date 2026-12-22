import { Button, Group, Modal, Stack, Text, TextInput } from "@mantine/core";
import { useState, type FormEvent } from "react";
import { DataTable, type Column } from "./DataTable";
import { timeText } from "./dates";
import { Notice } from "./Notice";
import { notifyError, notifyInfo } from "./SignIn";

type Token = { id: string; name: string; created_at: string; last_used_at: string | null };

/** The API's words, else `fallback`: a lost connection's TypeError ("Failed to fetch") is the browser's, not ours. */
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);
const when = (at: string | null) => (at ? timeText(at) : "Never");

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

/** Personal tokens for an assistant (the owner's `/mcp`, a client admin's `/app/mcp`): create one, see it once, revoke.
 * `create` answers the new token, `revoke` is done once the API has refused it; both reject with words to show. `onMade`
 * hears the token on show, for the connection steps, and null once it is revoked. */
export function Tokens<T extends Token>({
  tokens,
  loading,
  failed,
  onRetry,
  create,
  revoke,
  onMade,
  columns = [],
}: {
  tokens: T[];
  loading: boolean;
  failed: boolean;
  onRetry: () => void;
  create: (name: string) => Promise<{ id: string; token: string }>;
  revoke: (id: string) => Promise<void>;
  onMade: (token: string | null) => void;
  /** More about each token, before its actions (the owner's: may it create clients). */
  columns?: Column<T>[];
}) {
  const [name, setName] = useState("");
  const [made, setMade] = useState<{ id: string; token: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<Token | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const show = (next: typeof made) => (setMade(next), onMade(next?.token ?? null));

  async function add(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      show(await create(name));
      setName("");
    } catch (error) {
      notifyError(reason(error, "Couldn't create the token."));
    } finally {
      setBusy(false);
    }
  }

  /** After a person confirms: one request per token (its button is busy meanwhile). */
  async function end(t: Token) {
    setConfirming(null);
    setRevoking(t.id);
    try {
      await revoke(t.id);
      notifyInfo("Token revoked", `Assistants using ${t.name} are signed out.`);
      if (made?.id === t.id) show(null); // its panel and steps would show a dead token
    } catch (error) {
      notifyError(reason(error, "Couldn't revoke the token."));
    } finally {
      setRevoking(null);
    }
  }

  return (
    <>
      <form onSubmit={(e) => void add(e)}>
        <Group align="flex-end" gap="xs">
          <TextInput required label="Token name" description="What it's for, e.g. Claude Code" maxLength={80} value={name} onChange={(e) => setName(e.currentTarget.value)} />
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
          ...columns,
          {
            key: "revoke",
            header: "Actions",
            align: "right",
            render: (t) => (
              <Button variant="default" size="compact-sm" aria-label={`Revoke ${t.name}`} loading={revoking === t.id} disabled={revoking !== null} onClick={() => setConfirming(t)}>
                Revoke
              </Button>
            ),
          },
        ]}
        rows={tokens}
        rowKey={(t) => t.id}
        loading={loading}
        error={failed ? "Couldn't load your tokens." : null}
        onRetry={onRetry}
        emptyText="No tokens yet."
      />
      <Modal opened={confirming !== null} onClose={() => setConfirming(null)} title={`Revoke ${confirming?.name ?? "token"}?`}>
        <Stack gap="md">
          <Text size="sm">Assistants using this token stop working at once. To connect them again you make a new token.</Text>
          <Group justify="flex-end" gap="xs">
            <Button variant="default" onClick={() => setConfirming(null)}>
              Keep it
            </Button>
            <Button onClick={() => confirming && void end(confirming)}>Revoke</Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}
