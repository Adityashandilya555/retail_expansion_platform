import { ActionIcon, Group, Paper, Pill, Text, Textarea } from "@mantine/core";
import { ArrowUp } from "lucide-react";
import type { Ref } from "react";

/** Where a person writes to the assistant: Enter sends, Shift+Enter starts a new line. `mentions` are what they pointed
 * at on the canvas, as chips they can take off again. */
export function Composer<M extends { id: string; label: string }>({
  ref,
  label,
  placeholder,
  value,
  onChange,
  mentions,
  onMentions,
  busy,
  onSend,
}: {
  ref?: Ref<HTMLTextAreaElement>;
  label: string;
  placeholder: string;
  value: string;
  onChange: (value: string) => void;
  mentions: M[];
  onMentions: (mentions: M[]) => void;
  busy: boolean;
  onSend: () => void;
}) {
  return (
    <Paper
      component="form"
      onSubmit={(e) => {
        e.preventDefault();
        onSend();
      }}
      withBorder
      radius="lg"
      p="xs"
      m="sm"
      mb={4}
    >
      {mentions.length > 0 && (
        <Pill.Group px={4} pb={6}>
          {mentions.map((m) => (
            <Pill key={m.id} withRemoveButton removeButtonProps={{ "aria-label": `Remove ${m.label}` }} onRemove={() => onMentions(mentions.filter((x) => x.id !== m.id))}>
              {m.label}
            </Pill>
          ))}
        </Pill.Group>
      )}
      <Textarea
        ref={ref}
        aria-label={label}
        placeholder={placeholder}
        variant="unstyled"
        styles={{ input: { paddingInline: 6 } }}
        autosize
        minRows={2}
        maxRows={8}
        value={value}
        onChange={(e) => onChange(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            onSend();
          }
        }}
      />
      <Group justify="space-between" px={4} wrap="nowrap">
        <Text size="xs" c="dimmed">
          Enter sends; Shift+Enter starts a new line.
        </Text>
        <ActionIcon type="submit" size="lg" radius="xl" aria-label="Send" loading={busy}>
          <ArrowUp size={17} aria-hidden />
        </ActionIcon>
      </Group>
    </Paper>
  );
}
