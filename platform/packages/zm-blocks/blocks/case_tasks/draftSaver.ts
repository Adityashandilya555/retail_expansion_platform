// Saved answers of an open step (issue 478): what changed in the form since the last save goes to the API two seconds
// after the last change, on Save, before the step changes hands and when the form closes. Apart from React, so one save
// runs at a time whatever the form renders.
type Values = Record<string, unknown>;

export const AUTOSAVE_MS = 2000;

/** Where saving stands, as the form says it: "" when everything is saved. */
export type SaveState = string;
export const CHANGED = "Not saved yet";
export const SAVING = "Saving…";
export const CONFLICT = "conflict"; // drawn as an alert with Reload

/** What a save came to: the draft's new version, a conflict (someone else saved in between), or why it failed. */
export type SaveResult = { version: number } | { conflict: true } | { message: string };

const empty = (v: unknown) => v === undefined || v === "" || v === null;
const same = (a: unknown, b: unknown) => (empty(a) && empty(b)) || JSON.stringify(a) === JSON.stringify(b);

export class DraftSaver {
  private values: Values | null = null;
  private saved: Values = {};
  private timer: ReturnType<typeof setTimeout> | undefined;
  private running: Promise<boolean> | null = null;
  private allowed = false;
  private paused = false;
  private conflict = false;

  constructor(
    public version: number, // of the saved answers this form shows
    private readonly send: (changes: Values, version: number) => Promise<SaveResult>,
    private readonly onState: (state: SaveState) => void,
  ) {}

  /** Someone else saved in between: what this form shows is out of date until it is reloaded. */
  get conflicted() {
    return this.conflict;
  }

  /** Saving or submitting found newer answers: nothing goes over them until this form is reloaded. */
  lost() {
    this.conflict = true;
    this.onState(CONFLICT);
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
      clearTimeout(this.timer);
      while (this.running) await this.running;
    } else this.schedule();
  }

  /** Save what changed, now. False when it isn't saved: a conflict, or a failure `onState` tells. */
  async flush(): Promise<boolean> {
    clearTimeout(this.timer);
    while (this.running) await this.running; // of several waiting, one goes on and the others wait for it
    if (this.paused || !this.allowed) return true; // nothing of theirs to save
    if (this.conflict) return false;
    const changes = this.changes();
    if (Object.keys(changes).length === 0) return true;
    this.running = this.save(changes);
    try {
      return await this.running;
    } finally {
      this.running = null;
    }
  }

  private changes(): Values {
    return Object.fromEntries(
      Object.entries(this.values ?? {})
        .filter(([k, v]) => !same(v, this.saved[k]))
        .map(([k, v]) => [k, empty(v) ? null : v]),
    );
  }

  private schedule() {
    clearTimeout(this.timer);
    if (!this.allowed || this.paused || this.conflict) return;
    const changed = Object.keys(this.changes()).length > 0;
    if (!this.running) this.onState(changed ? CHANGED : "");
    if (!changed) return;
    this.timer = setTimeout(() => void this.flush(), AUTOSAVE_MS);
  }

  private async save(changes: Values): Promise<boolean> {
    this.onState(SAVING);
    let result: SaveResult;
    try {
      result = await this.send(changes, this.version);
    } catch {
      result = { message: "Try again." };
    }
    if ("version" in result) {
      this.version = result.version;
      this.saved = { ...this.saved, ...changes };
      this.onState("");
      this.schedule(); // typed while it was on its way
      return true;
    }
    if ("conflict" in result) this.lost();
    else this.onState(`Not saved: ${result.message}`); // the next change, or Save, tries again
    return false;
  }
}
