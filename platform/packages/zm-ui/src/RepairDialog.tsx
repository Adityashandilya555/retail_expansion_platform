import { Button, Group, List, Loader, Modal, Select, Stack, Text, Textarea } from "@mantine/core";
import { useState } from "react";
import { Notice } from "./Notice";

/** What a repair would do, as the API's preview answers it. */
export type RepairPreview = {
  cancels: { task_id: string; name: string; stage: string }[];
  starts: string[];
  /** What the repair means for the stages' cleanup (issue 247). */
  notes?: string[];
};

type Props = {
  opened: boolean;
  onClose: () => void;
  title: string;
  /** The stages the person may pick, with their names. */
  stages: { value: string; label: string }[];
  stage: string | null;
  onStage: (stage: string | null) => void;
  preview: RepairPreview | undefined;
  previewLoading: boolean;
  /** Why the repair can't be done, from the preview or the repair itself. */
  error?: string | undefined;
  busy: boolean;
  onConfirm: (reason: string) => void;
};

/**
 * The confirmation screen of a case repair (move to a stage, skip a stage, reopen): the stage, what would be
 * cancelled and started, and a required reason. Shared by the case page and the owner console, which supply the
 * requests.
 */
export function RepairDialog({ opened, onClose, title, stages, stage, onStage, preview, previewLoading, error, busy, onConfirm }: Props) {
  const [reason, setReason] = useState("");
  const [wasOpened, setWasOpened] = useState(opened);
  if (opened !== wasOpened) {
    setWasOpened(opened);
    if (opened) setReason(""); // each repair starts without the last one's reason
  }
  const name = (key: string) => stages.find((s) => s.value === key)?.label ?? key;
  const ready = !!stage && !!preview && reason.trim().length > 0 && !busy;
  return (
    <Modal
      opened={opened}
      onClose={() => !busy && onClose()} // never mid-request: its answer would land unseen
      closeOnEscape={!busy}
      closeOnClickOutside={!busy}
      title={title}
    >
      <Stack>
        <Select label="Stage" data={stages} value={stage} onChange={onStage} allowDeselect={false} />
        {previewLoading && (
          <Group role="status" gap="xs">
            <Loader size="xs" aria-hidden />
            <Text size="sm">Checking what this changes…</Text>
          </Group>
        )}
        {preview && (
          <Stack gap="xs">
            <Text size="sm" fw={600}>
              Open tasks that will be cancelled
            </Text>
            {preview.cancels.length === 0 ? (
              <Text size="sm">None.</Text>
            ) : (
              <List size="sm" aria-label="Cancelled tasks">
                {preview.cancels.map((t) => (
                  <List.Item key={t.task_id}>
                    {t.name} ({name(t.stage)})
                  </List.Item>
                ))}
              </List>
            )}
            <Text size="sm" fw={600}>
              Stages that will start
            </Text>
            {preview.starts.length === 0 ? (
              <Text size="sm">None.</Text>
            ) : (
              <List size="sm" aria-label="Started stages">
                {preview.starts.map((k) => (
                  <List.Item key={k}>{name(k)}</List.Item>
                ))}
              </List>
            )}
            {!!preview.notes?.length && (
              <Notice tone="warning" title="Cleanup">
                {preview.notes.map((n) => (
                  <Text key={n} size="sm">
                    {n}
                  </Text>
                ))}
              </Notice>
            )}
          </Stack>
        )}
        {error && (
          <Notice tone="error" title="Can't do this">
            <Text size="sm">{error}</Text>
          </Notice>
        )}
        <Textarea label="Reason" description="Shown in the activity." required value={reason} onChange={(e) => setReason(e.currentTarget.value)} />
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button loading={busy} disabled={!ready} onClick={() => onConfirm(reason.trim())}>
            Confirm
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
