// The second step of an owner's sign-in (issue 727): the code from their authenticator app, setting one up, the
// recovery codes shown once, and the code asked again before something that can't be undone or shows a password.
import { Anchor, Button, Code, Group, List, Modal, Stack, Text, TextInput } from "@mantine/core";
import type { components } from "@zm/api-client";
import { CopyCode, notifyError } from "@zm/ui";
import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, giveCode, must } from "./session";

export type Step = components["schemas"]["SignInStep"];
type Answer<T> = { data?: T; error?: { detail?: string | null; code?: string | null } };
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);

function CodeField({ value, onChange, recovery = true }: { value: string; onChange: (v: string) => void; recovery?: boolean }) {
  return (
    <TextInput
      label="Code"
      description={recovery ? "The six digits your authenticator app shows now, or a recovery code." : "The six digits your authenticator app shows now."}
      autoComplete="one-time-code"
      inputMode={recovery ? "text" : "numeric"}
      required
      minLength={6}
      maxLength={40}
      data-autofocus
      autoFocus
      value={value}
      onChange={(e) => onChange(e.currentTarget.value)}
    />
  );
}

/** Ten codes, seen once: each signs in when the phone isn't there. */
export function RecoveryCodes({ codes, onDone }: { codes: string[]; onDone: () => void }) {
  return (
    <Stack>
      <Text size="sm">Keep these ten recovery codes in your password manager. Each signs you in once when you don't have your phone. They aren't shown again.</Text>
      <CopyCode label="Copy the recovery codes">{codes.join("\n")}</CopyCode>
      <Button onClick={onDone}>I have kept them</Button>
    </Stack>
  );
}

/** After the password: the code, or an authenticator app first. `onIn` once there is a session. */
export function GiveCode({ step, onIn }: { step: Step; onIn: () => void }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [codes, setCodes] = useState<string[] | null>(null);
  const setup = step.step === "setup";

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    const answer = await giveCode(step.ticket, code.trim());
    setBusy(false);
    if ("error" in answer) {
      setCode("");
      return notifyError(answer.error);
    }
    if (answer.recovery.length > 0) return setCodes(answer.recovery);
    onIn();
  }

  if (codes) return <RecoveryCodes codes={codes} onDone={onIn} />;
  return (
    <form onSubmit={submit}>
      <Stack>
        {setup && (
          <>
            <Text size="sm">Your account needs a second step. In an authenticator app (1Password, Google Authenticator, Apple Passwords) add an account with this key:</Text>
            <Code block aria-label="Setup key">
              {(step.secret ?? "").replace(/(.{4})(?=.)/g, "$1 ")}
            </Code>
            <List size="sm">
              <List.Item>Name: Z-Matrix. Type: time-based.</List.Item>
              <List.Item>
                On this device: <Anchor href={step.link ?? undefined}>open it in your authenticator</Anchor>.
              </List.Item>
            </List>
            <Text size="sm">Then type the code it shows.</Text>
          </>
        )}
        <CodeField value={code} onChange={setCode} recovery={!setup} />
        <Button type="submit" loading={busy} fullWidth>
          {setup ? "Set up and sign in" : "Sign in"}
        </Button>
      </Stack>
    </form>
  );
}

const NOT_GIVEN = "Nothing was done: no code was given.";

/** Runs a call that may ask for the code again. `run` gives the call its header; `dialog` goes into the page. */
export function useCodeAgain(): { run: <T>(call: (header: { "X-Owner-Code"?: string }) => Promise<Answer<T>>) => Promise<Answer<T>>; dialog: ReactNode } {
  const [open, setOpen] = useState(false);
  const [code, setCode] = useState("");
  const [wrong, setWrong] = useState<string | null>(null);
  const waiting = useRef<((code: string | null) => void) | null>(null);
  const turn = useRef<Promise<unknown>>(Promise.resolve()); // one question at a time: a second call's waits for it
  const answer = (given: string | null) => {
    setOpen(false);
    setCode("");
    waiting.current?.(given);
    waiting.current = null;
  };

  async function run<T>(call: (header: { "X-Owner-Code"?: string }) => Promise<Answer<T>>): Promise<Answer<T>> {
    let got = await call({});
    for (let tries = 0; got.error?.code === "code_needed"; tries++) {
      const why = tries > 0 ? (got.error.detail ?? "That code isn't right.") : null;
      const asked = turn.current.then(
        () =>
          new Promise<string | null>((done) => {
            waiting.current = done;
            setWrong(why);
            setOpen(true);
          }),
      );
      turn.current = asked;
      const given = await asked;
      if (given === null) return { error: { detail: NOT_GIVEN } };
      got = await call({ "X-Owner-Code": given });
    }
    return got;
  }

  const dialog = (
    <Modal opened={open} onClose={() => answer(null)} title="Your code, once more">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          e.stopPropagation(); // the form this was asked from stays as it is
          answer(code.trim());
        }}
      >
        <Stack>
          {wrong && (
            <Text size="sm" role="alert">
              {wrong}
            </Text>
          )}
          <CodeField value={code} onChange={setCode} />
          <Group justify="flex-end">
            <Button variant="default" onClick={() => answer(null)}>
              Cancel
            </Button>
            <Button type="submit">Go on</Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
  return { run, dialog };
}

/** One's own second step: how many recovery codes are left, new ones, and another phone. */
export function OwnSecondStep({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<Step | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);
  const close = () => {
    setCode("");
    setStep(null);
    setCodes(null);
    onClose();
  };
  async function act(what: () => Promise<void>) {
    if (code.trim().length < 6) return notifyError("Give the code your authenticator app shows first.");
    setBusy(true);
    try {
      await what();
      setCode("");
    } catch (e) {
      notifyError(reason(e, "Couldn't do that. Try again."));
    } finally {
      setBusy(false);
    }
  }
  const body = { code: code.trim() };
  return (
    <Modal opened={opened} onClose={close} title="Your second step">
      {codes ? (
        <RecoveryCodes codes={codes} onDone={close} />
      ) : step ? (
        <GiveCode step={step} onIn={close} />
      ) : (
        <Stack>
          <Text size="sm">Give the code of the phone you have now. With a new phone in hand and the old one gone, use a recovery code.</Text>
          <CodeField value={code} onChange={setCode} />
          <Group justify="flex-end">
            <Button variant="default" loading={busy} onClick={() => void act(async () => setCodes((await must(api.POST("/owner/me/recovery-codes", { body }))).recovery_codes))}>
              New recovery codes
            </Button>
            <Button loading={busy} onClick={() => void act(async () => setStep(await must(api.POST("/owner/me/second-step", { body }))))}>
              Set up another phone
            </Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}
