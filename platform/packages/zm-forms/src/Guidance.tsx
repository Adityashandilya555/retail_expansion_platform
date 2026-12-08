// A field's `help` (S3-55): guidance under its input, and an `info` field's body. Light formatting only, never HTML:
// paragraphs (a blank line), `**bold**`, `[links](https://...)` and `- ` bullets.
import { Anchor, List, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";

const LINK = /^(?:https?:\/\/|mailto:)[^\s)]+$/;

/** Bold and links in one line of text; a link opens in a new tab, and only http(s) and mailto links are links.
 * One left-to-right scan with indexOf (no regex over the line), so a long line without closing marks stays linear. */
function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let plain = 0; // start of the text not yet emitted
  let at = 0;
  const emit = (from: number, node: ReactNode, to: number) => {
    if (from > plain) out.push(text.slice(plain, from));
    out.push(node);
    plain = at = to;
  };
  // where the next "**" and "](" are, found once and reused until the scan passes them (-1: none left); for that
  // "](": the ")" ending its href, whether the href is a link, and the last "]" before it (a label can't hold one)
  let bold = text.indexOf("**");
  let close = -1;
  let paren = -1;
  let linkable = false;
  let lastBracket = -1;
  const nextClose = (from: number) => {
    close = text.indexOf("](", from);
    if (close < 0) return;
    if (paren < close + 2) paren = text.indexOf(")", close + 2);
    if (paren < 0) {
      close = -1; // no ")" after this "](": no link from here on
      return;
    }
    linkable = LINK.test(text.slice(close + 2, paren));
    lastBracket = text.lastIndexOf("]", close - 1);
  };
  nextClose(0);
  while (at < text.length) {
    if (bold >= 0 && bold < at) bold = text.indexOf("**", at);
    if (close >= 0 && close <= at) nextClose(at + 1);
    if (at === bold) {
      const shut = text.indexOf("**", at + 2);
      if (shut < 0) bold = -1; // no closing ** further on: nothing after this is bold
      else if (shut > at + 2) {
        emit(at, <strong key={at}>{text.slice(at + 2, shut)}</strong>, shut + 2);
        continue;
      }
    } else if (text[at] === "[" && close > at + 1 && linkable && lastBracket <= at) {
      emit(
        at,
        <Anchor key={at} href={text.slice(close + 2, paren)} target="_blank" rel="noopener noreferrer" inherit>
          {text.slice(at + 1, close)}
        </Anchor>,
        paren + 1,
      );
      continue;
    }
    at += 1;
  }
  if (plain < text.length) out.push(text.slice(plain));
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
