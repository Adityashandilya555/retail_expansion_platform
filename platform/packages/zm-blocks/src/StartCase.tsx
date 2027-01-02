// "New <case>" (S3-02): a flow's start form in a modal. Submitting starts the case
// (`POST /app/cases`) and opens its page; the API sends the form only to users who may start the
// flow, so the button shows only for them.
import { Button, Group, Modal, useMatches } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { ZmForm, type FormSchema, type ZmFormProps } from "@zm/forms";
import { notifyError, notifyInfo } from "@zm/ui";
import { useMemo, useRef, useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { fileApi, peopleLoader, picksLoader, uniqueChecker, useBlocksApi } from "./api";
import type { AppUi } from "./registry";

/** Extra `ZmForm` props are forwarded to the form over its own `files` and `loadPeople`. */
export type StartCaseProps = Omit<ZmFormProps, "schema" | "layout" | "onSubmit"> & {
  flow: AppUi["flows"][number];
  /** Draws the button that opens the form; a plain one unless given. */
  button?: (label: string, open: () => void) => ReactNode;
  /** The form is open from the start: a link to it (issue 740). */
  openAtFirst?: boolean;
};

/** How long a start may take before the modal unlocks and says so (S3-10); a retry sends the same key. */
export const START_TIMEOUT_MS = 30_000;
const NO_ANSWER = "The server didn't answer. Try again.";

/** A short FNV-1a hash of a string, to tell one start-form schema from another. */
function fnv1a(text: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0).toString(36);
}

/** "New <case>" (e.g. "New Site") and its start form, full screen below `sm`; nothing when the
 * flow has no start form. While a submit is in flight the modal can't be closed, so its answer
 * (the case page, or an error) never lands after the person thinks they cancelled.
 *
 * S3-10: each opened form has an Idempotency-Key, kept across retries, so a retry after a lost
 * answer lands on the case the first request started. Closing (Escape, the close button) keeps
 * what was typed, and a click outside doesn't close; only a case started or Discard clears it. A
 * request with no answer in 30 s unlocks the modal. */
export function StartCase({ flow, button, openAtFirst = false, ...form }: StartCaseProps) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const navigate = useNavigate();
  const [opened, setOpened] = useState(openAtFirst);
  const [sending, setSending] = useState(false);
  // one form = one key: a new form (after a start or Discard) remounts ZmForm empty with a new key
  const [form_, setForm] = useState(() => ({ n: 0, key: crypto.randomUUID() }));
  const fresh = () => setForm((f) => ({ n: f.n + 1, key: crypto.randomUUID() }));
  // a send that got no answer may still have started a case: Discard says so (its key goes with the form)
  const unanswered = useRef(false);
  const inFlight = useRef(false); // `sending` lags a render: a second submit in the same tick must not start a second case
  const fullScreen = useMatches({ base: true, sm: false });
  const files = useMemo(() => fileApi(api, { flow: flow.key }), [api, flow.key]); // no case yet: no versions
  const loadPeople = useMemo(() => peopleLoader(api, { flow: flow.key }), [api, flow.key]);
  const loadPicks = useMemo(() => picksLoader(api, `start:${flow.key}`), [api, flow.key]);
  const checkUnique = useMemo(() => uniqueChecker(api, { flow: flow.key }), [api, flow.key]);
  const start = flow.start_form;
  // the whole start form (fields and layout), not just its property names: a type, label or layout
  // change is a different form, and what was typed against the old one is not kept
  const schemaKey = fnv1a(JSON.stringify(start ? [start.schema, start.layout] : null));
  const [seenKey, setSeenKey] = useState(schemaKey);
  if (seenKey !== schemaKey && !sending) {
    // a new release changed the form: remount it empty, under a new Idempotency-Key. Not under a
    // send in flight: a retry after a lost answer must keep that send's key (the `finally`
    // re-renders once it ends, and this runs then)
    setSeenKey(schemaKey);
    fresh();
  }
  if (!start) return null;

  const title = `New ${flow.case_label}`;
  const submit: ZmFormProps["onSubmit"] = async (values) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setSending(true);
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), START_TIMEOUT_MS);
    try {
      const { data, error, response } = await api.POST("/app/cases", {
        body: { flow: flow.key, values },
        params: { header: { "Idempotency-Key": form_.key } },
        signal: abort.signal,
      });
      if (!data) {
        if (response.status === 422 && error?.errors) return error.errors;
        notifyError(error?.detail ?? `Couldn't start this ${flow.case_label.toLowerCase()}.`);
        return;
      }
      unanswered.current = false;
      if (response.status === 200) {
        // a repeat of a send that had started the case: that case, as it was then
        notifyInfo(`This ${flow.case_label.toLowerCase()} was already started`, "Changes made after the first send weren't saved.");
      }
      // the new case lists in every case table, and its first task is in someone's inbox
      void queries.invalidateQueries({ queryKey: ["app", "cases"] });
      void queries.invalidateQueries({ queryKey: ["app", "tasks"] });
      setOpened(false);
      fresh();
      navigate(`/app/cases/${encodeURIComponent(data.code)}`);
    } catch {
      // no answer in time, or the request never got one: the case may have started, and a retry's same key finds it
      unanswered.current = true;
      notifyError(abort.signal.aborted ? NO_ANSWER : "Couldn't reach the server. Try again.");
    } finally {
      clearTimeout(timer);
      inFlight.current = false;
      setSending(false);
    }
  };
  return (
    <>
      {button ? button(title, () => setOpened(true)) : <Button onClick={() => setOpened(true)}>{title}</Button>}
      <Modal
        opened={opened}
        onClose={() => setOpened(false)}
        closeOnEscape={!sending}
        closeOnClickOutside={false} // a stray click mustn't hide what was typed
        keepMounted // closed, the form keeps its values until a case starts or Discard
        title={title}
        size="lg"
        fullScreen={fullScreen}
        // replaces the theme's closeButtonProps, so it keeps the label
        closeButtonProps={{ "aria-label": "Close", disabled: sending }}
      >
        <ZmForm
          // a release that changes the start form starts a new one, rather than keep values for fields it dropped
          key={`${form_.n}:${seenKey}`}
          caseLabel={flow.case_label}
          files={files}
          loadPeople={loadPeople}
          loadPicks={loadPicks}
          checkUnique={checkUnique}
          {...form}
          schema={start.schema as FormSchema}
          layout={start.layout as ZmFormProps["layout"]}
          onSubmit={submit}
        />
        <Group justify="flex-end" mt="xs">
          <Button
            variant="subtle"
            color="gray"
            size="xs"
            disabled={sending}
            onClick={() => {
              if (unanswered.current) {
                notifyInfo("The earlier send may still have started it", `Check the list before starting this ${flow.case_label.toLowerCase()} again.`);
                unanswered.current = false;
              }
              fresh();
              setOpened(false);
            }}
          >
            Discard
          </Button>
        </Group>
      </Modal>
    </>
  );
}
