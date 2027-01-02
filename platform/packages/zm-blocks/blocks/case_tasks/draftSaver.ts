// Saved answers of an open step (issue 478): what changed in the form since the last save goes to the API two seconds
// after the last change, on Save, before the step changes hands and when the form closes. Apart from React, so one save
// runs at a time whatever the form renders.
import { pause } from "../../src/untilAnswered";

type Values = Record<string, unknown>;
type Seen = Record<string, number>;
/** A value to choose; `saved`: the other one is in the step's saved answers. */
type Open = { field: string; saved: boolean };

export const AUTOSAVE_MS = 2000;

/** Where saving stands, as the form says it: "" when everything is saved. */
export type SaveState = string;
export const CHANGED = "Not saved yet";
export const SAVING = "Saving…";
export const WEAK = "Weak connection. Not saved yet, trying again…";
const REFUSED = "Not saved: ";
export const CONFLICT = "conflict"; // drawn as an alert with Sync

/** What a save came to: the draft's new version, a conflict (someone else saved in between), or why it failed. */
export type SaveResult = { version: number } | { conflict: true } | { message: string };
/** After these many tries without a reply (about an hour) only the next change, or Save, tries again. */
const MOST_TRIES = 70;

const empty = (v: unknown) => v === undefined || v === "" || v === null;
export const same = (a: unknown, b: unknown) => (empty(a) && empty(b)) || JSON.stringify(a) === JSON.stringify(b);

export class DraftSaver {
  private values: Values | null = null;
  private saved: Values = {};
  private timer: ReturnType<typeof setTimeout> | undefined;
  private running: Promise<boolean> | null = null;
  private allowed = false;
  private paused = false;
  private conflict = false;
  /** Changes sent whose reply never came: they may be saved or not, so they go again as they were before anything newer,
   * which the API knows for the same save. */
  private unanswered: Values | null = null;
  private tries = 0;
  private sent: Values | null = null; // what the form held as it was submitted
  private choosing: Open[] = [];
  state: SaveState = "";

  constructor(
    public version: number, // of the saved answers this form shows
    private readonly send: (changes: Values, version: number, over: Seen) => Promise<SaveResult>,
    private onState: (state: SaveState) => void,
    public over: Seen = {}, // the case's rows its answers are given over (issue 477): as the form was opened, or last synced
    private readonly ended?: AbortSignal, // the person signed out: the next one saves nothing of theirs
  ) {}

  /** Whoever draws it from now on: a form that was closed may be opened again. */
  tellTo(onState: (state: SaveState) => void) {
    this.onState = onState;
  }

  private tell(state: SaveState) {
    this.state = state;
    this.onState(state);
  }

  /** Whether closing the page now loses something typed. */
  get unsaved() {
    return this.choosing.length > 0 || this.unanswered !== null || Object.keys(this.changes()).length > 0;
  }

  /** The fields where the person has yet to choose between their value and another's: theirs is only in this form, and isn't
   * saved over one in the saved answers before they do. */
  choose(open: Open[]) {
    const before = this.choosing.length;
    this.choosing = open;
    if (before !== open.length) this.schedule();
  }

  private get undecided() {
    return this.choosing.flatMap((c) => (c.saved ? [c.field] : []));
  }

  /** Something typed that is still to be saved: once whoever typed it may save. */
  get owed() {
    return this.allowed && this.unsaved;
  }

  /** What the form holds; null while nothing was typed. */
  get typed() {
    return this.values;
  }

  /** Whether something was typed after the submit's `pause`. */
  get typedSince() {
    return !same(this.values, this.sent);
  }

  /** What the form held when its answers were last in step with the saved ones; `now` while nothing was typed. */
  base(now: Values): Values {
    return this.values ? this.saved : now;
  }

  /** The form took over answers saved elsewhere: from here on it is over `version`, and `saved` is what they are. */
  rebase(version: number, saved: Values, now: Values, seen: Seen) {
    this.version = version;
    this.over = { ...this.over, ...seen };
    this.saved = { ...this.base(now), ...saved };
    this.values ??= now;
    this.conflict = false;
    this.unanswered = null;
    this.tell("");
    this.schedule();
  }

  /** `work` with no save on its way: a reply that came after it would undo what it brings. */
  async apart(work: () => Promise<void>) {
    clearTimeout(this.timer);
    while (this.running) await this.running;
    const done = work();
    this.running = done.then(
      () => true,
      () => false,
    );
    try {
      await done;
    } finally {
      this.running = null;
      this.schedule();
    }
  }

  /** Before a submit names the version: a save nobody knows the end of is sent again, and what was typed since when the
   * submit leaves something out (`all`). Throws while there is no reply. */
  async settle(all = false) {
    while (!this.conflict) {
      const changes = this.unanswered ?? (all ? this.changes() : {});
      if (Object.keys(changes).length === 0) return;
      this.unanswered = changes;
      const result = await this.send(changes, this.version, this.over);
      if (!("version" in result)) return this.refused(result);
      this.took(changes, result.version);
    }
  }

  private refused(result: Exclude<SaveResult, { version: number }>) {
    this.unanswered = null; // it wasn't saved
    if ("conflict" in result) this.lost();
    else this.tell(`${REFUSED}${result.message}`); // the next change, or Save, tries again
  }

  /** Why what was typed won't be saved by itself. */
  get stuck() {
    return this.conflict ? "These answers changed elsewhere." : this.state.startsWith(REFUSED) ? this.state.slice(REFUSED.length) : "";
  }

  private took(changes: Values, version: number) {
    this.version = version;
    this.saved = { ...this.saved, ...changes };
    this.unanswered = null;
    this.tries = 0;
  }

  /** Someone else saved in between: what this form shows is out of date until it is synced. */
  get conflicted() {
    return this.conflict;
  }

  /** Saving or submitting found newer answers: nothing goes over them until this form is synced. */
  lost() {
    this.conflict = true;
    this.tell(CONFLICT);
  }

  /** Only whoever holds the step may save; what was typed before taking it is saved once they do. */
  allow(allowed: boolean) {
    if (this.allowed === allowed) return;
    this.allowed = allowed;
    this.schedule();
  }

  change(values: Values, before: Values) {
    if (!this.values) this.saved = before; // what the form opened with
    this.values = values;
    this.schedule();
  }

  /** While the step is being submitted: true waits for a save on its way, and starts no other. */
  async pause(paused: boolean) {
    this.paused = paused;
    if (paused) {
      this.sent = this.values;
      clearTimeout(this.timer);
      while (this.running) await this.running;
    } else this.schedule();
  }

  /** Save what changed, now. False when it isn't saved: a conflict, a value still to choose, or a failure `onState` tells. */
  async flush(): Promise<boolean> {
    clearTimeout(this.timer);
    while (this.running) await this.running; // of several waiting, one goes on and the others wait for it
    if (!this.allowed || this.ended?.aborted) return true; // nothing of theirs to save
    if (this.paused) return !this.unsaved;
    if (this.conflict) return false;
    const again = this.unanswered;
    const changes = again ?? this.changes();
    if (Object.keys(changes).length === 0) return this.undecided.length === 0;
    this.running = this.save(changes);
    try {
      if (!(await this.running)) return false;
    } finally {
      this.running = null;
    }
    return again ? this.flush() : this.undecided.length === 0; // and what was typed since
  }

  private changes(): Values {
    return Object.fromEntries(
      Object.entries(this.values ?? {})
        .filter(([k, v]) => !same(v, this.saved[k]) && !this.undecided.includes(k))
        .map(([k, v]) => [k, empty(v) ? null : v]),
    );
  }

  private schedule() {
    clearTimeout(this.timer);
    if (!this.allowed || this.paused || this.conflict) return;
    const changed = Object.keys(this.changes()).length > 0;
    if (!this.running) this.tell(this.unanswered ? WEAK : changed ? CHANGED : "");
    if (!changed && !this.unanswered) return;
    this.timer = setTimeout(() => void this.flush(), AUTOSAVE_MS);
  }

  private async save(changes: Values): Promise<boolean> {
    this.tell(SAVING);
    let result: SaveResult;
    try {
      result = await this.send(changes, this.version, this.over);
    } catch {
      this.unanswered = changes;
      this.tell(WEAK);
      clearTimeout(this.timer);
      if (!this.paused && this.tries < MOST_TRIES) this.timer = setTimeout(() => void this.flush(), pause(this.tries++));
      return false;
    }
    if ("version" in result) {
      this.took(changes, result.version);
      this.tell("");
      this.schedule(); // typed while it was on its way
      return true;
    }
    this.refused(result);
    return false;
  }
}
