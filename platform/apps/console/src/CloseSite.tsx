// An owner closes one case, on any flow and release, with a reason (issue 526): always allowed, whatever the flow offers.
import { Button } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CloseCaseDialog, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { invalidateSites } from "./RepairSite";
import { api, must } from "./session";

type Site = { clientId: string; code: string };

export function CloseSite({ disabled = false, ...site }: Site & { disabled?: boolean }) {
  const [opened, setOpened] = useState(false);
  return (
    <>
      <Button variant="default" size="compact-sm" disabled={disabled} onClick={() => setOpened(true)}>
        Close this case
      </Button>
      {opened && <Closing {...site} onClose={() => setOpened(false)} />}
    </>
  );
}

function Closing({ clientId, code, onClose }: Site & { onClose: () => void }) {
  const queries = useQueryClient();
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const params = { path: { client_id: clientId, code } };
  const preview = useQuery({
    queryKey: ["close", clientId, code],
    retry: false,
    gcTime: 0, // read again each time it opens
    queryFn: () => must(api.GET("/owner/clients/{client_id}/cases/{code}/close/preview", { params })),
  });
  async function send(body: { reason: string; skip_cleanup: boolean }) {
    if (sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const done = await must(api.POST("/owner/clients/{client_id}/cases/{code}/close", { params, body }));
      notifyInfo(done.status === "closing" ? "Closing: clean-up steps first" : "Closed", code);
      onClose();
      await Promise.all([invalidateSites(queries, clientId), queries.invalidateQueries({ queryKey: ["clients", "overview"] })]);
    } catch (e) {
      const message = e instanceof Error && e.message !== "Request failed" ? e.message : "Couldn't close this case.";
      setRefused(message);
      notifyError(message);
    } finally {
      setSending(false);
    }
  }
  return (
    <CloseCaseDialog
      onClose={onClose}
      code={code}
      preview={preview.data}
      previewLoading={preview.isFetching}
      error={refused ?? (preview.isError ? preview.error.message : undefined)}
      busy={sending}
      onConfirm={(body) => void send(body)}
    />
  );
}
