// The live preview (issue 740): one screen of the draft in the client app, in a frame that follows the edits, for a window
// beside the chat. The client app asks for the draft again by itself; here a new 15-minute read-only token is asked for
// before the old one ends and handed to the frame, as long as this view is open and its owner signed in. The token can't
// renew itself. Each side takes a message only from the other's address and window (apps/web livePreview.ts).
import { Anchor, Box, Group, SegmentedControl, Stack, Text } from "@mantine/core";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { onWeb, personaAs } from "./Preview";
import { DEVICES, type Device } from "./PreviewGrid";
import { ScreenBar, type At } from "./Screens";
import { api } from "./session";

const TOKEN_MESSAGE = "zm:preview-token";
const ENDED_MESSAGE = "zm:preview-ended";
const BLOCK_MESSAGE = "zm:preview-block";
const AT_MESSAGE = "zm:preview-at";
const TAKEN_MESSAGE = "zm:preview-token-taken";
const EARLY_S = 120; // a new token this long before the old one ends
const AGAIN_MS = 5000; // after one that couldn't be had
const ANSWER_MS = 10_000; // how long the frame has to say it took one
const NOT_TAKEN = `The client app doesn't take this preview's next token, so it ends within minutes. Its setting VITE_CONSOLE_URL has to be ${window.location.origin}, and the app built again after that.`;

type Width = "fit" | Device;

/** The frame's word on what it shows, taken apart: it is another app's message. */
function atOf(data: unknown): At {
  const { screen, as, draft } = data as Record<string, unknown>;
  const text = (v: unknown) => (typeof v === "string" ? v : null);
  return { screen: text(screen), as: text(as), draft: text(draft) };
}

/** `/clients/:id/preview?open=<screen>&as=<persona>`: what the assistant's `preview_link` gives. */
export function LivePreview() {
  const { id = "" } = useParams();
  const [params, setParams] = useSearchParams();
  // the screen of the link, then each the screen check goes on to: the address says which, so a reload keeps it
  const [open, as] = [params.get("open"), params.get("as")];
  const [turn, setTurn] = useState(0); // Next screen loads the frame again, also for the screen it was opened on
  const asked = useMemo(() => ({ open, as, turn }), [open, as, turn]);
  const [at, setAt] = useState<At | null>(null); // what the frame says it shows now
  const [block, setBlock] = useState<string | null>(null); // the one last pressed under "Show block names"
  const [src, setSrc] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [width, setWidth] = useState<Width>("fit");
  const room = useRef<HTMLDivElement>(null);
  const [{ w, h }, setRoom] = useState({ w: 0, h: 0 });
  const frame = useRef<HTMLIFrameElement>(null);
  const renewNow = useRef<() => void>(() => undefined);
  const unanswered = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const chosen = useRef<{ token: string; shows: string; open: string | null } | null>(null);

  /** Whom to ask the token for, and what the frame then shows. "Initiator only" has no seat of its own, so its token is
   * the first persona's, as in the client page's Preview. */
  const who = useCallback(async () => {
    if (asked.as && asked.as !== "initiator") return { token: asked.as, shows: asked.as };
    const had = chosen.current; // the draft can't name anybody while it can't be drawn
    if (had && (asked.as || had.open === asked.open)) return { token: had.token, shows: asked.as ?? had.shows };
    const { data, error } = await api.GET("/owner/clients/{client_id}/preview/personas", { params: { path: { client_id: id }, query: asked.open ? { screen: asked.open } : {} } });
    const first = data?.find((p) => p.key !== "initiator")?.key;
    if (!first) throw new Error(error?.detail ?? "The draft has nobody to preview it as yet.");
    chosen.current = { token: first, shows: (asked.open ? data?.[0]?.key : null) ?? first, open: asked.open }; // who sees that screen comes first
    return { token: first, shows: asked.as ?? chosen.current.shows };
  }, [asked, id]);

  useEffect(() => {
    let open = true;
    let asking = false;
    let started = false; // another screen starts another frame, with a token of its own
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function renew() {
      if (asking) return;
      asking = true;
      clearTimeout(timer);
      let next = AGAIN_MS;
      try {
        const { token, shows } = await who();
        const { data, error } = await api.POST("/owner/clients/{client_id}/preview-token", { params: { path: { client_id: id } }, body: { as: personaAs(token), renew: true } });
        if (!open) return;
        if (!data) throw new Error(error?.detail ?? "Couldn't open the preview.");
        setProblem(null);
        if (started) {
          frame.current?.contentWindow?.postMessage({ type: TOKEN_MESSAGE, token: data.access_token }, new URL(onWeb("/")).origin);
          clearTimeout(unanswered.current);
          unanswered.current = setTimeout(() => setProblem(NOT_TAKEN), ANSWER_MS);
        } else {
          started = true;
          setAt(null); // until the new frame says what it shows
          const q = new URLSearchParams({ as: shows, ...(asked.open ? { open: asked.open } : {}) });
          setSrc(onWeb(`/preview?${q.toString()}#${data.access_token}`));
        }
        next = Math.max(data.expires_in - EARLY_S, 5) * 1000;
      } catch (e) {
        if (open) setProblem(e instanceof Error && !(e instanceof TypeError) ? e.message : "Can't reach Z-Matrix right now.");
      } finally {
        asking = false;
        if (open) timer = setTimeout(() => void renew(), next);
      }
    }
    renewNow.current = () => void renew();
    void renew();
    return () => {
      open = false; // closed or signed out: nothing renews it any more, and its last token ends by itself
      clearTimeout(timer);
      clearTimeout(unanswered.current);
    };
  }, [asked, id, who]);

  useEffect(() => {
    if (!room.current) return;
    const watch = new ResizeObserver(([now]) => now && setRoom({ w: Math.floor(now.contentRect.width), h: Math.floor(now.contentRect.height) }));
    watch.observe(room.current);
    return () => watch.disconnect();
  }, []);

  useEffect(() => {
    function hear(e: MessageEvent<unknown>) {
      if (e.origin !== new URL(onWeb("/")).origin || e.source !== frame.current?.contentWindow) return;
      const { type, said } = (e.data ?? {}) as { type?: unknown; said?: unknown };
      if (type === ENDED_MESSAGE) renewNow.current();
      if (type === TAKEN_MESSAGE) {
        clearTimeout(unanswered.current);
        setProblem((was) => (was === NOT_TAKEN ? null : was)); // a slow one
      }
      if (type === AT_MESSAGE) setAt(atOf(e.data));
      if (type === BLOCK_MESSAGE && typeof said === "string") setBlock(said.slice(0, 300));
    }
    window.addEventListener("message", hear);
    return () => window.removeEventListener("message", hear);
  }, []);

  const drawn = width === "fit" ? w : DEVICES[width];
  const scale = drawn > 0 ? Math.min(1, w / drawn) : 1;
  return (
    <Stack gap={0} h="100vh">
      <Group justify="space-between" gap="xs" px="md" py="xs" style={{ borderBottom: "1px solid var(--mantine-color-default-border)" }}>
        <Group gap="md">
          <Anchor component={Link} to={`/clients/${id}`} size="sm">
            Back to the client
          </Anchor>
          <Text component="h1" size="sm" fw={600}>
            Live preview
          </Text>
          <Text size="sm" role={problem && src ? "alert" : undefined}>
            {problem && src ? problem : "Follows every edit of the draft."}
          </Text>
        </Group>
        <SegmentedControl
          size="xs"
          aria-label="Width"
          value={width}
          onChange={(v) => setWidth(v as Width)}
          data={[
            { value: "fit", label: "This window" },
            { value: "phone", label: "Phone" },
            { value: "tablet", label: "Tablet" },
            { value: "desktop", label: "Desktop" },
          ]}
        />
      </Group>
      <ScreenBar
        clientId={id}
        asked={{ screen: open, as }}
        at={at}
        block={block}
        onGo={(next) => {
          setBlock(null);
          setAt(null);
          setTurn((n) => n + 1);
          setParams({ open: next.screen, as: next.as });
        }}
      />
      <Box ref={room} flex={1} mih={0} style={{ overflow: "hidden", display: "flex", justifyContent: "center" }}>
        {src ? (
          <Box w={drawn * scale} h={h}>
            <iframe
              key={src}
              ref={frame}
              title="Live preview"
              src={src}
              allow="clipboard-write"
              width={drawn}
              height={h / scale}
              style={{ border: 0, transform: `scale(${scale})`, transformOrigin: "0 0" }}
            />
          </Box>
        ) : (
          <Text p="xl" role="status">
            {problem ? `The draft can't be shown yet. It opens here once it can: ${problem}` : "Opening the preview…"}
          </Text>
        )}
      </Box>
    </Stack>
  );
}
