import { Button, Group, List, Loader, Modal, Select, Stack, Text, Textarea } from "@mantine/core";
import { useState } from "react";
import { Notice } from "./Notice";

/** What a repair would do, as the API's preview answers it. */
export type RepairPreview = {
  cancels: { task_id: string; name: string; stage: string }[];
  starts: string[];
  /** What else the repair means: for a stage's cleanup (issue 247), and for the work that started on what comes again
   * (issue 550). */
  notes?: string[];
  /** Who is told of it, one line per open step (issue 550). */
  told?: string[];
};

type Props = {
  opened: boolean;
  onClose: () => void;
  title: string;
  /** The stages (or, to reopen one step, the steps) the person may pick, with their names. */
  stages: { value: string; label: string }[];
  /** What they pick: a stage unless it says so. */
  picks?: "Stage" | "Step";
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
 * The confirmation screen of a case repair (move to a stage, skip a stage, reopen a step or the case): the stage, what would be
 * cancelled and started, and a required reason. Shared by the case page and the owner console, which supply the
 * requests.
 */
export function RepairDialog({ opened, onClose, title, stages, picks = "Stage", stage, onStage, preview, previewLoading, error, busy, onConfirm }: Props) {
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
        <Select label={picks} data={stages} value={stage} onChange={onStage} allowDeselect={false} />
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
                    {picks === "Stage" ? `${t.name} (${name(t.stage)})` : t.name}
                  </List.Item>
                ))}
              </List>
            )}
            {picks === "Stage" && (
              <>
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
              </>
            )}
            {!!preview.notes?.length && (
              <Notice tone="warning" title="What else this means">
                {preview.notes.map((n) => (
                  <Text key={n} size="sm">
                    {n}
                  </Text>
                ))}
              </Notice>
            )}
            {!!preview.told?.length && (
              <>
                <Text size="sm" fw={600}>
                  Who will be told
                </Text>
                <List size="sm" aria-label="Told">
                  {preview.told.map((t, i) => (
                    <List.Item key={i}>{t}</List.Item>
                  ))}
                </List>
              </>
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
