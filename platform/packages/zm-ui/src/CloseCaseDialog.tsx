import { Button, Checkbox, Group, List, Loader, Modal, Stack, Text, Textarea } from "@mantine/core";
import { useState } from "react";
import { Notice } from "./Notice";
import { TONE_COLORS } from "./theme";

/** What closing the case would do, as the API's preview answers it. */
export type ClosePreview = {
  /** The open steps that go. */
  tasks: string[];
  /** The finished stages whose clean-up steps would run first. */
  cleanup: string[];
  /** Clean-up steps run already: only skipping them ends the case now. */
  cleaning: boolean;
  /** Open cases this one started. */
  linked: number;
};

type Props = {
  onClose: () => void;
  code: string;
  preview: ClosePreview | undefined;
  previewLoading: boolean;
  /** Why the case can't be closed, from the preview or the close itself. */
  error?: string | undefined;
  busy: boolean;
  onConfirm: (body: { reason: string; skip_cleanup: boolean }) => void;
};

/**
 * Close a case at any point (issue 526): the steps that go, its clean-up steps or their skipping, and a required
 * reason. Shared by the case page and the owner console, which supply the requests and mount it while it is open.
 */
export function CloseCaseDialog({ onClose, code, preview, previewLoading, error, busy, onConfirm }: Props) {
  const [reason, setReason] = useState("");
  const [skip, setSkip] = useState(false);
  const cleaning = preview?.cleaning ?? false;
  const cleanup = preview?.cleanup ?? [];
  const skipping = skip && (cleaning || cleanup.length > 0);
  const ready = !!preview && reason.trim().length > 0 && !busy && (!cleaning || skipping);
  return (
    <Modal
      opened
      onClose={() => !busy && onClose()} // never mid-request: its answer would land unseen
      closeOnEscape={!busy}
      closeOnClickOutside={!busy}
      title={`Close ${code}`}
    >
      <Stack>
        <Text size="sm">The case ends as closed. Its data and history stay, and it can be reopened.</Text>
        {previewLoading && (
          <Group role="status" gap="xs">
            <Loader size="xs" aria-hidden />
            <Text size="sm">Checking what this changes…</Text>
          </Group>
        )}
        {preview && preview.tasks.length > 0 && (
          <Stack gap={4}>
            <Text size="sm" fw={600}>
              Open steps that go
            </Text>
            <List size="sm" aria-label="Open steps that go">
              {preview.tasks.map((name, i) => (
                <List.Item key={i}>{name}</List.Item>
              ))}
            </List>
          </Stack>
        )}
        {cleaning && <Text size="sm">Its clean-up steps are running. It closes by itself when they are done.</Text>}
        {cleanup.length > 0 && <Text size="sm">{`Clean-up steps run first, for: ${cleanup.join(", ")}.`}</Text>}
        {(cleaning || cleanup.length > 0) && (
          <Checkbox label="Skip the clean-up steps and close now" checked={skip} onChange={(e) => setSkip(e.currentTarget.checked)} />
        )}
        {!!preview?.linked && <Text size="sm">{preview.linked === 1 ? "1 case it opened goes on." : `${preview.linked} cases it opened go on.`}</Text>}
        {error && (
          <Notice tone="error" title="Can't close it">
            <Text size="sm">{error}</Text>
          </Notice>
        )}
        <Textarea label="Reason" description="Shown in the activity." required maxLength={1000} value={reason} onChange={(e) => setReason(e.currentTarget.value)} />
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button color={TONE_COLORS.error} loading={busy} disabled={!ready} onClick={() => onConfirm({ reason: reason.trim(), skip_cleanup: skipping })}>
            Close case
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
