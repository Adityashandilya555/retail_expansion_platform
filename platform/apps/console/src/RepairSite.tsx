// An owner's repair of one case (issue 333): move it to a stage, skip one, reopen one step, reopen a closed one, through the repair's
// preview → confirm. Used by Running sites (a case by code) and the release change's sites that need a fix (issue 434).
import { Button, Menu } from "@mantine/core";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { notifyError, notifyInfo, RepairDialog } from "@zm/ui";
import { useState } from "react";
import { api } from "./session";

/** After a repair, a reopen or a finished move: the release change and its preview look again (a site's outcome may
 * have changed), and so does what sits under ["migration", clientId] (the rehearsal log). */
export async function invalidateSites(queries: QueryClient, clientId: string): Promise<void> {
  await Promise.all([
    queries.invalidateQueries({ queryKey: ["migration", clientId] }),
    queries.invalidateQueries({ queryKey: ["release-change", clientId] }),
    queries.invalidateQueries({ queryKey: ["release-change-preview", clientId] }),
  ]);
}

type RepairAction = "move" | "skip" | "step" | "reopen";
const REPAIRS: Record<RepairAction, string> = { move: "Move to stage", skip: "Skip stage", step: "Reopen a step", reopen: "Reopen" };

/** repair a case as an owner (always allowed): move it to a stage, skip one, reopen one step, reopen a closed one. The stages are
 * those of the case's own release (not the draft's), so any case can be repaired, closed or on the active release. */
export function RepairSite({ clientId, code, label = "Repair", disabled = false }: { clientId: string; code: string; label?: string; disabled?: boolean }) {
  const queries = useQueryClient();
  const [action, setAction] = useState<RepairAction | null>(null);
  const [stage, setStage] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const path = { client_id: clientId, code };
  const found = useQuery({
    queryKey: ["repair-stages", clientId, code],
    enabled: action !== null && action !== "step",
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/stages", { params: { path } });
      if (!data) throw new Error(error?.detail ?? "Couldn't read this case's stages.");
      return data;
    },
  });
  const steps = useQuery({
    queryKey: ["repair", clientId, code, "steps"],
    enabled: action === "step",
    retry: false,
    gcTime: 0, // what can be reopened moves with the case
    queryFn: async () => {
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/steps", { params: { path } });
      if (!data) throw new Error(error?.detail ?? "Couldn't read this case's steps.");
      return data;
    },
  });
  // a step is sent with its stage; `stage` holds what was picked, a step's key or a stage's
  const target = action === "step" ? { stage: steps.data?.find((s) => s.step === stage)?.stage ?? "", step: stage } : { stage: stage ?? "" };
  const none = action === "step" && steps.data?.length === 0 ? "No step can be reopened on its own now. Move the case to a stage instead." : undefined;
  const stages =
    action === "step" ? (steps.data ?? []).map((s) => ({ value: s.step, label: `${s.name} (${s.stage_name})` })) : (found.data ?? []).map((st) => ({ value: st.key, label: st.name }));
  const preview = useQuery({
    queryKey: ["repair", clientId, code, action, stage],
    enabled: action !== null && stage !== null,
    retry: false,
    queryFn: async () => {
      if (!action || !stage) throw new Error("nothing picked");
      const { data, error } = await api.GET("/owner/clients/{client_id}/cases/{code}/repair/preview", { params: { path, query: { action, ...target } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't check this repair.");
      return data;
    },
  });
  const close = () => {
    setAction(null);
    setStage(null);
    setRefused(undefined);
  };
  async function send(reason: string) {
    if (!action || !stage || sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/owner/clients/{client_id}/cases/{code}/repair", { params: { path }, body: { action, ...target, reason } });
      if (!data) {
        const message = error?.detail ?? "Couldn't repair this case.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Repaired", `${code}: ${REPAIRS[action].toLowerCase()} done.`);
      close();
      await invalidateSites(queries, clientId);
    } finally {
      setSending(false);
    }
  }
  const pick = (a: RepairAction) => {
    setAction(a);
    setStage(null);
  };
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm" aria-label={label === "Repair" ? `Repair ${code}` : label} disabled={disabled}>
            {label}
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Item onClick={() => pick("move")}>{REPAIRS.move}</Menu.Item>
          <Menu.Item onClick={() => pick("skip")}>{REPAIRS.skip}</Menu.Item>
          <Menu.Item onClick={() => pick("step")}>{REPAIRS.step}</Menu.Item>
          <Menu.Item onClick={() => pick("reopen")}>{REPAIRS.reopen}</Menu.Item>
        </Menu.Dropdown>
      </Menu>
      <RepairDialog
        opened={action !== null}
        onClose={close}
        title={action ? `${REPAIRS[action]}: ${code}` : "Repair"}
        stages={stages}
        picks={action === "step" ? "Step" : "Stage"}
        stage={stage}
        onStage={setStage}
        preview={preview.data}
        previewLoading={preview.isFetching}
        error={refused ?? none ?? (steps.isError ? steps.error.message : found.isError ? found.error.message : preview.isError ? preview.error.message : undefined)}
        busy={sending}
        onConfirm={(reason) => void send(reason)}
      />
    </>
  );
}
