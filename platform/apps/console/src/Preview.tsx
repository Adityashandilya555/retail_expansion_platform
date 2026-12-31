// Preview (#42, S2-08): the draft in the client app, as one persona (a department level, a region,
// a role holder or a person holding several of them, as the API lists them), in a new tab, beside what the draft changes against
// the live release, and the compare grid (S3-42, PreviewGrid). The API hands out a 15-minute
// read-only token; it goes to the client app in the URL fragment, which no server sees.
import { Anchor, Button, Group, NativeSelect, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import { CompareGrid } from "./PreviewGrid";
import { Changes } from "./Publish";
import { api, must } from "./session";

const WEB = import.meta.env.VITE_WEB_URL ?? "http://localhost:5173";

/** `path` on the client app (zm-web), where Preview opens and invite links (#169) point. A
 * trailing `/` on VITE_WEB_URL doesn't double the slash. */
export const onWeb = (path: string) => new URL(path, WEB).href;

/** A persona's key (`legal:3,design:3@west+cfo`, `+cfo`: `X-Preview-As`) as the preview token's `as`: every
 * department level and role it holds. */
export function personaAs(key: string) {
  const [held = "", ...roles] = key.split("+");
  const memberships = (held ? held.split(",") : []).map((seat) => {
    const [at = "", region] = seat.split("@");
    const [department = "", level] = at.split(":");
    return { department, level: Number(level), region: region ?? null };
  });
  return { memberships, roles };
}

export function PreviewPanel({ clientId, disabled }: { clientId: string; disabled?: boolean }) {
  const path = { params: { path: { client_id: clientId } } };
  // under the draft's key, so a draft change refetches it; 422 while the draft can't be published
  const listed = useQuery({ queryKey: ["draft", clientId, "personas"], queryFn: () => must(api.GET("/owner/clients/{client_id}/preview/personas", path)) });
  const diff = useQuery({ queryKey: ["diff", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/diff", path)) });
  const [picked, setPicked] = useState("");
  const [busy, setBusy] = useState(false);
  const [comparing, setComparing] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const why = useId();

  const personas = (listed.data ?? []).map((p) => ({ value: p.key, label: p.label }));
  const persona = picked || personas[0]?.value;

  async function open() {
    if (!persona) return;
    // the token's role is only the default: `as` in the URL picks the persona shown (S3-42)
    const member = persona === "initiator" ? (personas[0]?.value ?? "") : persona;
    // opened before the request, while the click still counts as the owner's: a tab opened after
    // an await is a blocked pop-up
    const tab = window.open("", "_blank");
    setBusy(true);
    setFailed(null);
    try {
      const body = { as: personaAs(member), renew: false };
      const { access_token } = await must(api.POST("/owner/clients/{client_id}/preview-token", { ...path, body }));
      const url = onWeb(`/preview?as=${encodeURIComponent(persona)}#${access_token}`);
      if (tab) {
        tab.opener = null;
        tab.location.replace(url);
      } else window.open(url, "_blank", "noopener");
    } catch (e) {
      tab?.close();
      setFailed(e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't open the preview.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Stack gap="xs">
      <Group align="flex-end" gap="xs">
        <NativeSelect label="Preview as" value={persona ?? ""} disabled={personas.length === 0} onChange={(e) => setPicked(e.currentTarget.value)} data={personas} />
        <Button variant="default" loading={busy} disabled={disabled || !persona} aria-describedby={failed ? why : undefined} onClick={() => void open()}>
          Preview
        </Button>
        <Button variant="default" disabled={disabled || !persona} onClick={() => setComparing(true)}>
          Compare
        </Button>
        {/* a window to keep beside the chat: it follows every edit and stays open (issue 740) */}
        <Anchor href={`/clients/${clientId}/preview${persona ? `?as=${encodeURIComponent(persona)}` : ""}`} target="_blank" rel="noopener" size="sm" pb={8}>
          Live preview
        </Anchor>
      </Group>
      {comparing && (
        <CompareGrid clientId={clientId} personas={personas} opened onClose={() => setComparing(false)} />
      )}
      {failed && (
        <Text id={why} size="sm" role="alert">
          {failed}
        </Text>
      )}
      {diff.data &&
        (diff.data.groups.length ? (
          <Changes diff={diff.data} label="Changes against the live release" />
        ) : (
          <Text size="sm">The draft matches the live release.</Text>
        ))}
    </Stack>
  );
}
