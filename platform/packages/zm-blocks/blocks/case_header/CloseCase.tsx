import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CloseCaseDialog, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import type { CaseDetail } from "../../src/cases";

/** issue 526: close the case with a reason, mounted while its dialog is open; offered when the API says `can_close`. */
export function CloseCase({ c, onClose }: { c: CaseDetail; onClose: () => void }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const params = { path: { code: c.code } };
  const preview = useQuery({
    queryKey: ["app", "case", c.code, "close"],
    retry: false,
    gcTime: 0, // read again each time it opens
    queryFn: async () => {
      const { data, error } = await api.GET("/app/cases/{code}/close/preview", { params });
      if (!data) throw new Error(error?.detail ?? "Couldn't check this case.");
      return data;
    },
  });
  const send = async (body: { reason: string; skip_cleanup: boolean }) => {
    if (sending) return;
    setSending(true);
    setRefused(undefined);
    const failed = (why?: string | null) => {
      const message = why ?? "Couldn't close this case.";
      setRefused(message);
      notifyError(message);
    };
    try {
      const { data, error } = await api.POST("/app/cases/{code}/close", { params, body });
      if (!data) return failed(error?.detail);
      notifyInfo(data.status === "closing" ? "Closing: clean-up steps first" : "Closed", c.code);
      onClose();
      await Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } catch {
      failed(); // the connection dropped
    } finally {
      setSending(false);
    }
  };
  return (
    <CloseCaseDialog
      onClose={onClose}
      code={c.code}
      preview={preview.data}
      previewLoading={preview.isFetching}
      error={refused ?? (preview.isError ? preview.error.message : undefined)}
      busy={sending}
      onConfirm={(body) => void send(body)}
    />
  );
}
