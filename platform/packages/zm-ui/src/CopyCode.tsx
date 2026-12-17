import { ActionIcon, Box, Code, Text, Tooltip } from "@mantine/core";
import { useClipboard } from "@mantine/hooks";
import { Check, Copy } from "lucide-react";

/** A code block to paste somewhere else (a command, a config) with a copy icon in its corner, like a chat's code
 * blocks: one click puts the whole block on the clipboard, and the icon turns to a check for a moment. The block
 * stays selectable by hand when the browser has no clipboard (plain http) or refuses it, which it then says. */
export function CopyCode({ children, label = "Copy" }: { children: string; label?: string }) {
  const clipboard = useClipboard({ timeout: 2000 });
  return (
    <Box pos="relative">
      <Code block pr={44}>
        {children}
      </Code>
      <Tooltip label={clipboard.copied ? "Copied" : label} withArrow position="left" opened={clipboard.copied || undefined}>
        <ActionIcon
          variant="subtle"
          color={clipboard.copied ? undefined : "gray"}
          aria-label={clipboard.copied ? "Copied" : label}
          onClick={() => clipboard.copy(children)}
          pos="absolute"
          top={6}
          right={6}
        >
          {clipboard.copied ? <Check size={16} aria-hidden /> : <Copy size={16} aria-hidden />}
        </ActionIcon>
      </Tooltip>
      {clipboard.error && (
        <Text size="xs" role="alert" mt={4}>
          This browser didn't let us copy. Select the text and copy it yourself.
        </Text>
      )}
    </Box>
  );
}
