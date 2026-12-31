// The screen check (issue 740): before a Publish a person looks at every screen of the draft, each as a role that sees it,
// and presses Looks right. A screen that changed is asked for again, and only that one. Nothing but this button passes a
// screen: an assistant gives the links and waits.
import { Anchor, Button, CopyButton, Group, List, Paper, Stack, Text, Textarea } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, timeText } from "@zm/ui";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { api, must } from "./session";

export type ScreenOut = components["schemas"]["ScreenOut"];
export const isLeft = (s: ScreenOut) => s.state === "not yet" || s.state === "changed since";
const same = (a: ScreenOut, b: ScreenOut) => a.screen === b.screen && a.digest === b.digest;

/** The draft's screens; `live`: asked again while the draft is being edited beside it. */
export function useScreens(clientId: string, live = false) {
  return useQuery({
    queryKey: ["screens", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/screens", { params: { path: { client_id: clientId } } })),
    refetchInterval: live ? 3000 : false,
    retry: false,
  });
}

/** The live preview's address at a screen. */
export const previewPath = (clientId: string, s: Pick<ScreenOut, "screen" | "as">) => `/clients/${clientId}/preview?${new URLSearchParams({ open: s.screen, as: s.as }).toString()}`;

/** "as Legal L1, Legal L2 and 3 more": who sees a screen just so. */
export function rolesOf(s: ScreenOut): string {
  const more = s.roles.length - 2;
  return `as ${s.roles.slice(0, 2).join(", ")}${more > 0 ? ` and ${more} more` : ""}`;
}

/** How long the preview may still show the screen as it was, after this page heard that it changed (it asks every 2 to 3 s). */
export const REDRAW_MS = 6000;
/** Whether the screen shown changed just now, so the person may not have seen it yet: Looks right waits. */
function useJustChanged(screen: ScreenOut | undefined): boolean {
  const last = useRef(screen);
  const [changed, setChanged] = useState<string | null>(null);
  useEffect(() => {
    const before = last.current;
    last.current = screen;
    if (!screen || before?.screen !== screen.screen || before.digest === screen.digest) return;
    setChanged(screen.digest);
  }, [screen]);
  useEffect(() => {
    if (changed === null) return;
    const wait = setTimeout(() => setChanged(null), REDRAW_MS);
    return () => clearTimeout(wait);
  }, [changed]);
  return changed !== null && changed === screen?.digest;
}

const SHOWN = 5;
/** The screens nobody has looked at as they are now, each a link into the live preview (Publish and Build checks). */
export function ScreensLeft({ clientId }: { clientId: string }) {
  const screens = useScreens(clientId);
  const [all, setAll] = useState(false);
  const left = (screens.data ?? []).filter(isLeft);
  return (
    <Stack gap={4} align="flex-start">
      <List size="sm" aria-label="Screens nobody looked at">
        {(all ? left : left.slice(0, SHOWN)).map((s) => (
          <List.Item key={`${s.screen} ${s.digest}`}>
            <Anchor href={previewPath(clientId, s)} target="_blank" rel="noopener" size="sm" c="inherit" underline="always">
              {s.name}
            </Anchor>
            {`, ${rolesOf(s)}${s.state === "changed since" ? ": changed since somebody looked" : ""}`}
          </List.Item>
        ))}
      </List>
      {left.length > SHOWN && (
        <Button variant="subtle" size="compact-sm" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${left.length}`}
        </Button>
      )}
    </Stack>
  );
}

function stateOf(s: ScreenOut): string {
  if (s.state === "looked at") return `Looked at by ${s.by ?? "an owner"}${s.at ? `, ${timeText(s.at)}` : ""}`;
  if (s.state === "as published") return "As the live release has it";
  return s.state === "changed since" ? "Changed since somebody looked at it" : "Nobody has looked at it yet";
}

/** Above the live preview: the screen shown, Looks right and Change something, and the next one to look at. */
export function ScreenBar({ clientId, open, as, block, onGo }: { clientId: string; open: string | null; as: string | null; /** The block last pressed in the preview, by name. */ block: string | null; onGo: (screen: ScreenOut) => void }) {
  const queries = useQueryClient();
  const navigate = useNavigate();
  const screens = useScreens(clientId, true);
  const [busy, setBusy] = useState(false);
  const [changing, setChanging] = useState(false);
  const [wish, setWish] = useState("");
  const all = screens.data ?? [];
  const now = all.find((s) => s.screen === open && (as === null || s.as === as || s.members.includes(as)));
  const justChanged = useJustChanged(now);
  if (all.length === 0) return null; // a draft that can't be drawn: the preview says why
  const left = all.filter(isLeft);
  const at = now ? all.indexOf(now) : -1;
  const next = [...all.slice(at + 1), ...all.slice(0, Math.max(at, 0))].find(isLeft);

  async function looksRight(screen: ScreenOut) {
    setBusy(true);
    try {
      const body = { screen: screen.screen, digest: screen.digest };
      const answer = await must(api.POST("/owner/clients/{client_id}/draft/screens", { params: { path: { client_id: clientId } }, body }));
      queries.setQueryData(["screens", clientId], answer);
      void queries.invalidateQueries({ queryKey: ["checks", clientId] });
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : "Couldn't save that. Try again.");
      void queries.invalidateQueries({ queryKey: ["screens", clientId] });
    } finally {
      setBusy(false);
    }
  }

  const said = [now && `${now.name}, ${rolesOf(now)}.`, block && `${block}.`, wish.trim()].filter(Boolean).join(" ");
  return (
    <Paper component="section" aria-label="Screen check" radius={0} px="md" py="xs" style={{ borderBottom: "1px solid var(--mantine-color-default-border)" }}>
      <Group justify="space-between" gap="xs">
        <Stack gap={0} miw={0}>
          <Text size="sm" fw={600}>
            {now ? `${now.name}, ${rolesOf(now)}` : "Look at every screen before you publish"}
          </Text>
          <Text size="xs" role="status">
            {`${now ? `${justChanged ? "It changed just now: look again" : stateOf(now)}. ` : ""}${left.length === 0 ? "Every screen has been looked at." : `${left.length} of ${all.length} screens left to look at.`}`}
          </Text>
        </Stack>
        <Group gap="xs">
          {now && (
            <>
              <Button size="xs" loading={busy} disabled={!isLeft(now) || justChanged} onClick={() => void looksRight(now)}>
                Looks right
              </Button>
              <Button size="xs" variant="default" aria-expanded={changing} onClick={() => setChanging(!changing)}>
                Change something
              </Button>
            </>
          )}
          <Button size="xs" variant="default" disabled={!next || (now !== undefined && same(next, now))} onClick={() => next && (setChanging(false), setWish(""), onGo(next))}>
            {now ? "Next screen" : "Start"}
          </Button>
        </Group>
      </Group>
      {now && changing && (
        <Stack gap="xs" mt="xs" maw={720}>
          <Textarea
            label="What should change?"
            description={block ? `About: ${block}` : 'Turn on "Show block names" below and press a block to say which one you mean.'}
            value={wish}
            onChange={(e) => setWish(e.currentTarget.value)}
            maxLength={1000}
            autosize
            minRows={1}
          />
          <Group gap="xs">
            <CopyButton value={said}>
              {({ copied, copy }) => (
                <Button size="xs" disabled={!wish.trim()} onClick={copy}>
                  {copied ? "Copied: paste it in the chat" : "Copy for the assistant"}
                </Button>
              )}
            </CopyButton>
            <Button size="xs" variant="default" disabled={!wish.trim()} onClick={() => navigate(`/clients/${clientId}`, { state: { say: said } })}>
              Write it in the chat here
            </Button>
          </Group>
        </Stack>
      )}
    </Paper>
  );
}
