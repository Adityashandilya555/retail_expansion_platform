// The steps' submits on their way, apart from the pages that sent them: closing a form neither loses its answers nor their
// Idempotency-Key, and opening the step again finds both.
import type { ApiClient, components, paths } from "@zm/api-client";
import { notifyError } from "@zm/ui";
import type { Choice } from "../blocks/case_tasks/Sync";
import type { DraftSaver } from "../blocks/case_tasks/draftSaver";
import { untilAnswered, type Waiting } from "./untilAnswered";

export type SubmitBody = NonNullable<paths["/app/tasks/{task_id}/submit"]["post"]["requestBody"]>["content"]["application/json"];
type Version = () => Promise<number | undefined>;
/** A submit as the person pressed it. `body` is null until its first try, which names the version of the saved answers. */
type Sending = { key: string; wanted: SubmitBody; version: Version; body: SubmitBody | null };
/** A step's form that was closed: what its answers were given over, and what was typed. */
export type Closed = { page: components["schemas"]["TaskDetail"]; saver: DraftSaver; choices: Choice[] };
export type Step = {
  /** From the press until the person knows what came of it. */
  busy: boolean;
  /** Why no answer came yet. */
  waiting: Waiting | null;
  /** What was sent and may have landed or not: nobody knows yet. */
  last: Sending | null;
  /** The form the answers are in, while the step is closed: opened again, it goes on from there. */
  closed: Closed | null;
};

/** Whether an answer says what became of the submit. After any other the same one goes under the same key. */
const clear = (status: number) => status < 500 && ![401, 408, 429].includes(status);

class Sender {
  private readonly steps = new Map<string, Step>();
  private readonly listeners = new Set<() => void>();
  private readonly pages = new Set<(id: string) => void>();
  private readonly end = new AbortController();
  /** Aborted once the person signed out: nothing of theirs goes out after that. */
  readonly ended = this.end.signal;

  constructor(private readonly api: ApiClient) {}

  readonly get = (id: string) => this.steps.get(id);
  readonly subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };
  /** `done` hears which step was submitted, whichever page sent it. */
  readonly onDone = (done: (id: string) => void) => {
    this.pages.add(done);
    return () => void this.pages.delete(done);
  };
  done(id: string) {
    this.pages.forEach((done) => done(id));
  }
  private readonly ask = (e: BeforeUnloadEvent) => e.preventDefault(); // closing the page now would lose them

  private set(id: string, change: Partial<Step> | null) {
    if (this.ended.aborted) return;
    if (change) this.steps.set(id, { busy: false, waiting: null, last: null, closed: null, ...this.steps.get(id), ...change });
    else this.steps.delete(id);
    if (this.steps.size > 0) window.addEventListener("beforeunload", this.ask);
    else window.removeEventListener("beforeunload", this.ask);
    this.listeners.forEach((l) => l());
  }

  /** `work`: from the press until the person knows what came of it; undefined once the step is submitted. */
  async press<T>(id: string, work: () => Promise<T>): Promise<T> {
    this.set(id, { busy: true });
    let done = false;
    try {
      const said = await work();
      done = said === undefined;
      return said;
    } finally {
      if (done) this.set(id, null);
      else {
        this.set(id, { busy: false, waiting: null });
        this.tidy(id);
      }
    }
  }

  /** Kept only while nobody knows whether its answers landed, or what was typed is nowhere else. */
  private tidy(id: string) {
    const step = this.get(id);
    if (step && !step.busy && !step.last && !step.closed?.saver.unsaved) this.set(id, null);
  }

  /** The step's form was closed: what wasn't saved goes on being saved. */
  close(id: string, closed: Closed) {
    const { saver } = closed;
    if (!this.get(id) && !saver.owed) return;
    this.set(id, { closed });
    saver.tellTo(() => {
      this.tidy(id);
      // while it is being sent, whoever pressed hears why it wasn't
      if (saver.stuck && this.get(id) && !this.get(id)?.busy) notifyError(`${closed.page.task.name}: what you typed last isn't saved. ${saver.stuck} Open it again to see it.`);
    });
    void saver.flush().then(() => this.tidy(id));
  }

  /** It is open again, and holds its answers itself. */
  reopened(id: string) {
    if (!this.get(id)?.closed) return;
    this.set(id, { closed: null });
    this.tidy(id);
  }

  /** What `wanted` was answered; null after an hour without a clear answer. When an earlier press with other answers may have
   * landed, what became of it is asked first: `earlier` when it did. */
  async send(id: string, wanted: SubmitBody, version: Version) {
    const last = this.get(id)?.last;
    const again = last && JSON.stringify(last.wanted) === JSON.stringify(wanted);
    if (last && !again) {
      const old = await this.deliver(id, last);
      if (!old || old.data || !clear(old.response.status)) return { sent: old, earlier: !!old?.data };
    }
    return { sent: await this.deliver(id, { key: again ? last.key : crypto.randomUUID(), wanted, version, body: null }), earlier: false };
  }

  private async deliver(id: string, one: Sending) {
    this.set(id, { last: one });
    const answer = await untilAnswered(
      async (signal) => {
        one.body ??= { ...one.wanted, draft_version: await one.version() };
        return this.api.POST("/app/tasks/{task_id}/submit", { params: { path: { task_id: id }, header: { "Idempotency-Key": one.key } }, body: one.body, signal });
      },
      (waiting) => this.set(id, { waiting }),
      this.ended,
    );
    this.set(id, { waiting: null, ...(answer && clear(answer.response.status) && { last: null }) });
    return answer;
  }

  /** The step is no longer theirs to submit. */
  forget(id: string) {
    if (!this.get(id)?.busy) this.set(id, null);
  }

  stop() {
    this.end.abort();
    this.steps.clear();
    window.removeEventListener("beforeunload", this.ask);
  }
}

const senders = new WeakMap<ApiClient, Sender>();

/** The signed-in person's submits. */
export function senderOf(api: ApiClient): Sender {
  let found = senders.get(api);
  if (!found) senders.set(api, (found = new Sender(api)));
  return found;
}

/** The person signed out, or someone else is signed in now. */
export function stopSending(api: ApiClient) {
  senders.get(api)?.stop();
  senders.delete(api);
}
