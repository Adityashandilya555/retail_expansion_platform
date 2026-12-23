// Saved answers of an open step (issue 478): what changed in the form since the last save goes to the API two seconds
// after the last change, on Save, before the step changes hands and when the form closes. Apart from React, so one save
// runs at a time whatever the form renders.
type Values = Record<string, unknown>;

export const AUTOSAVE_MS = 2000;

export type SaveState =
  | { is: "clean" | "changed" | "saving" | "conflict" }
  | { is: "failed"; message: string };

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
  private told: SaveState["is"] = "clean";

  constructor(
    private version: number,
    private readonly send: (changes: Values, version: number) => Promise<SaveResult>,
    private readonly onState: (state: SaveState) => void,
  ) {}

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

  private tell(state: SaveState) {
    if (state.is === this.told && state.is !== "failed") return;
    this.told = state.is;
    this.onState(state);
  }

  private changes(): Values {
    const now = this.values ?? {};
    const keys = new Set([...Object.keys(this.saved), ...Object.keys(now)]);
    return Object.fromEntries([...keys].filter((k) => this.values && !same(now[k], this.saved[k])).map((k) => [k, empty(now[k]) ? null : now[k]]));
  }

  private schedule() {
    clearTimeout(this.timer);
    if (!this.allowed || this.paused || this.conflict) return;
    const changed = Object.keys(this.changes()).length > 0;
    if (!this.running) this.tell({ is: changed ? "changed" : "clean" });
    if (!changed) return;
    this.timer = setTimeout(() => void this.flush(), AUTOSAVE_MS);
  }

  private async save(changes: Values): Promise<boolean> {
    this.tell({ is: "saving" });
    let result: SaveResult;
    try {
      result = await this.send(changes, this.version);
    } catch {
      result = { message: "Check your connection and try again." };
    }
    if ("version" in result) {
      this.version = result.version;
      this.saved = { ...this.saved, ...changes };
      this.tell({ is: "clean" });
      this.schedule(); // typed while it was on its way
      return true;
    }
    if ("conflict" in result) {
      this.conflict = true;
      this.tell({ is: "conflict" });
    } else this.tell({ is: "failed", message: result.message }); // the next change, or Save, tries again
    return false;
  }
}
