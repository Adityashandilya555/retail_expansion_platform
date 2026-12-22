import { Alert, Button, Group, Modal, Stack, Text, Textarea } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { dateFormat, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import type { CaseDetail } from "../../src/cases";

/** When it was archived, with the year: that may be years ago. */
export const archivedAt = (at: string) => dateFormat({ day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" }).format(new Date(at));

/** issue 555: archive the case with a reason, mounted while its dialog is open; offered when the API says `can_archive`. */
export function ArchiveCase({ c, onClose }: { c: CaseDetail; onClose: () => void }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const send = async () => {
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/app/cases/{code}/archive", { params: { path: { code: c.code } }, body: { reason: reason.trim() } });
      if (!data) return setRefused(error?.detail ?? "Couldn't archive this case.");
      notifyInfo("Archived", c.code);
      onClose();
      await queries.invalidateQueries({ queryKey: ["app"] }); // every list and count may have shown it
    } catch {
      setRefused("Couldn't archive this case.");
    } finally {
      setSending(false);
    }
  };
  return (
    <Modal opened onClose={() => !sending && onClose()} title={`Archive ${c.code}`}>
      <Stack gap="sm">
        <Text size="sm">
          It leaves every list, search and open count. Nothing is deleted: it is on the Archive page, where it can be restored.
          {c.status === "open" && " It is paused, and its deadlines move on by the time it is away."}
        </Text>
        <Textarea
          label="Reason"
          description="Shown on the Archive page and in the activity."
          required
          maxLength={1000}
          value={reason}
          onChange={(e) => setReason(e.currentTarget.value)}
          error={refused}
        />
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={sending}>
            Cancel
          </Button>
          <Button loading={sending} disabled={!reason.trim()} onClick={() => void send()}>
            Archive
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

/** Restore an archived case: the one on its way, and the call. The case page's and the Archive page's button. */
export function useRestore(): [string | null, (code: string) => Promise<void>] {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  const restore = async (code: string) => {
    setBusy(code);
    try {
      const { data, error } = await api.POST("/app/cases/{code}/restore", { params: { path: { code } }, body: {} });
      if (!data) return notifyError(error?.detail ?? "Couldn't restore this case.");
      notifyInfo("Restored", code);
      await queries.invalidateQueries({ queryKey: ["app"] });
    } catch {
      notifyError("Couldn't restore this case.");
    } finally {
      setBusy(null);
    }
  };
  return [busy, restore];
}

/** issue 555: on an archived case's page, who put it away, when and why, and Restore for those who may. */
export function Archived({ c }: { c: CaseDetail }) {
  const [busy, restore] = useRestore();
  if (!c.archived) return null;
  const { at, by_name, reason } = c.archived;
  return (
    <Alert variant="light" color="gray" title={c.junked ? "In Junk" : "Archived"}>
      <Stack gap="xs" align="flex-start">
        <Text size="sm">
          {by_name ? `By ${by_name}` : "By itself"}, <time dateTime={at}>{archivedAt(at)}</time>
          {reason && `: ${reason}`}
        </Text>
        <Text size="sm">
          {c.junked
            ? "Nothing can be changed. It has to be taken out of Junk, on the Archive page, before it can be restored."
            : "It is in no list or search, and nothing can be changed until it is restored."}
        </Text>
        {c.can_restore && (
          <Button size="xs" loading={busy !== null} onClick={() => void restore(c.code)}>
            Restore
          </Button>
        )}
      </Stack>
    </Alert>
  );
}
