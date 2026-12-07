// A field's `help` (S3-55): guidance under its input, and an `info` field's body. Light formatting only, never HTML:
// paragraphs (a blank line), `**bold**`, `[links](https://...)` and `- ` bullets.
import { Anchor, List, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";

const INLINE = /\*\*([^*]+)\*\*|\[([^\]]+)\]\(((?:https?:\/\/|mailto:)[^\s)]+)\)/g;

/** Bold and links in one line of text; a link opens in a new tab, and only http(s) and mailto links are links. */
function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(INLINE)) {
    if (m.index > at) out.push(text.slice(at, m.index));
    out.push(
      m[1] !== undefined ? (
        <strong key={m.index}>{m[1]}</strong>
      ) : (
        <Anchor key={m.index} href={m[3]} target="_blank" rel="noopener noreferrer" inherit>
          {m[2]}
        </Anchor>
      ),
    );
    at = m.index + m[0].length;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}

const BULLET = /^\s*[-*]\s+/;

/** `text` as paragraphs and bullet lists, at `size`, dimmed unless `dimmed` is false. */
export function Guidance({ text, id, size = "xs", dimmed = true }: { text: string; id?: string; size?: "xs" | "sm"; dimmed?: boolean }) {
  const c = dimmed ? "dimmed" : undefined;
  const blocks = text
    .replaceAll("\r\n", "\n")
    .split(/\n\s*\n/)
    .map((b) => b.split("\n").filter((l) => l.trim()))
    .filter((lines) => lines.length > 0);
  return (
    <Stack gap={4} id={id}>
      {blocks.map((lines, i) =>
        lines.every((l) => BULLET.test(l)) ? (
          <List key={i} size={size} c={c} withPadding>
            {lines.map((l, j) => (
              <List.Item key={j}>{inline(l.replace(BULLET, ""))}</List.Item>
            ))}
          </List>
        ) : (
          <Text key={i} size={size} c={c}>
            {inline(lines.join(" "))}
          </Text>
        ),
      )}
    </Stack>
  );
}
