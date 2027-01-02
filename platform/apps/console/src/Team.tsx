// Our team (issue 727): every owner account, an invite by a link, switching one off and on, signing out everywhere.
// And one's own password: changed here, or set by a link from an invite or a mail (`/welcome`).
import { Anchor, Button, Group, Menu, Modal, PasswordInput, Stack, Text, TextInput } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { AuthCard, DataTable, InviteLink, notifyError, notifyInfo, PageHeader, StatusPill, type StatusTone, timeText } from "@zm/ui";
import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { GiveCode, useCodeAgain, type Step } from "./SecondStep";
import { api, changePassword, must, takeLink } from "./session";

type Owner = components["schemas"]["TeamOut"];
const STATUS: Record<Owner["status"], [StatusTone, string]> = { active: ["done", "Active"], invited: ["queued", "Invited"], suspended: ["closed", "Switched off"] };
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);

export function TeamPage() {
  const queries = useQueryClient();
  const team = useQuery({ queryKey: ["team"], queryFn: () => must(api.GET("/owner/team")) });
  const [inviting, setInviting] = useState(false);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [link, setLink] = useState<{ who: string; url: string; expires_at: string } | null>(null);
  const [off, setOff] = useState<Owner | null>(null); // asked about before it is switched off
  const [busy, setBusy] = useState(false);
  const code = useCodeAgain();

  async function act(what: () => Promise<unknown>, said?: [string, string]) {
    if (busy) return false; // one at a time
    setBusy(true);
    try {
      await what();
      if (said) notifyInfo(...said);
      await queries.invalidateQueries({ queryKey: ["team"] });
      return true;
    } catch (e) {
      notifyError(reason(e, "Couldn't do that. Try again."));
      return false;
    } finally {
      setBusy(false);
    }
  }
  const done = async (call: Promise<{ error?: { detail?: string | null } }>) => {
    const { error } = await call;
    if (error) throw new Error(error.detail ?? "Request failed");
  };
  const of = (o: Owner) => ({ params: { path: { owner_id: o.id } } });

  async function invite(e: FormEvent) {
    e.preventDefault();
    await act(async () => {
      const made = await must(code.run((header) => api.POST("/owner/team", { params: { header }, body: { email: email.trim(), name: name.trim() } })));
      setLink({ who: name.trim(), ...made });
      setInviting(false);
      setEmail("");
      setName("");
    });
  }

  return (
    <Stack gap="lg">
      <PageHeader title="Our team" description="Everyone with an account here reaches every client." actions={
          <Group gap="sm">
            <Anchor component={Link} to="/team/log" size="sm">
              What was done to clients
            </Anchor>
            <Button onClick={() => setInviting(true)}>Invite a colleague</Button>
          </Group>
        } />
      <DataTable<Owner>
        caption="Our team"
        rows={team.data ?? []}
        rowKey={(o) => o.id}
        loading={team.isPending}
        error={team.isError ? "Couldn't load the team." : null}
        onRetry={() => void team.refetch()}
        emptyText="Nobody yet"
        columns={[
          {
            key: "name",
            header: "Name",
            render: (o) => (
              <div>
                {o.name}
                {o.you && " (you)"}
                <Text size="xs" c="dimmed">
                  {o.email}
                </Text>
              </div>
            ),
          },
          { key: "status", header: "Account", render: (o) => <StatusPill tone={STATUS[o.status][0]}>{STATUS[o.status][1]}</StatusPill> },
          { key: "last_sign_in_at", header: "Last sign-in", render: (o) => (o.last_sign_in_at ? timeText(o.last_sign_in_at) : "—") },
          { key: "second_step", header: "Second step", render: (o) => (o.second_step ? "On" : "At their next sign-in") },
          { key: "sessions", header: "Signed-in browsers" },
          { key: "assistants", header: "Assistants" },
          {
            key: "id",
            header: "Change",
            render: (o) => (
              <Menu position="bottom-end" withinPortal hideDetached={false}>
                <Menu.Target>
                  <Button size="compact-sm" variant="default" aria-label={`Change ${o.name}'s account`}>
                    Change
                  </Button>
                </Menu.Target>
                <Menu.Dropdown>
                  {o.status === "suspended" ? (
                    <Menu.Item onClick={() => void act(() => done(api.POST("/owner/team/{owner_id}/on", of(o))), [`${o.name}'s account is on again`, "They sign in with the password they had."])}>Switch on</Menu.Item>
                  ) : (
                    <>
                      {!o.you && (
                        <Menu.Item onClick={() => void act(async () => setLink({ who: o.name, ...(await must(code.run((header) => api.POST("/owner/team/{owner_id}/link", { params: { ...of(o).params, header } })))) }))}>
                          {o.status === "invited" ? "New invite link" : "Link to set a new password"}
                        </Menu.Item>
                      )}
                      {o.status === "active" && (
                        <Menu.Item onClick={() => void act(() => done(api.POST("/owner/team/{owner_id}/sign-out", of(o))), [`${o.name} is signed out everywhere`, "Their assistants go on."])}>Sign out everywhere</Menu.Item>
                      )}
                      {o.second_step && !o.you && (
                        <Menu.Item
                          onClick={() =>
                            void act(
                              () => done(code.run((header) => api.POST("/owner/team/{owner_id}/second-step/off", { params: { ...of(o).params, header } }))),
                              ["Their second step is off", `${o.name} sets up a new one at their next sign-in.`],
                            )
                          }
                        >
                          Lost their phone
                        </Menu.Item>
                      )}
                      <Menu.Item onClick={() => setOff(o)}>Switch off</Menu.Item>
                    </>
                  )}
                </Menu.Dropdown>
              </Menu>
            ),
          },
        ]}
      />
      {code.dialog}
      <Modal opened={inviting} onClose={() => setInviting(false)} title="Invite a colleague">
        <form onSubmit={invite}>
          <Stack>
            <TextInput label="Name" required maxLength={120} value={name} onChange={(e) => setName(e.currentTarget.value)} />
            <TextInput label="Email" type="email" required maxLength={320} value={email} onChange={(e) => setEmail(e.currentTarget.value)} />
            <Group justify="flex-end">
              <Button type="submit" loading={busy}>
                Make the link
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>
      <Modal opened={link !== null} onClose={() => setLink(null)} title={`A link for ${link?.who ?? ""}`}>
        {link && (
          <Stack>
            <Text size="sm">Send it to them yourself, over something only they read.</Text>
            <InviteLink url={link.url} expiresAt={link.expires_at} emailed={null} />
          </Stack>
        )}
      </Modal>
      <Modal opened={off !== null} onClose={() => setOff(null)} title={`Switch off ${off?.name ?? ""}'s account?`}>
        <Stack>
          <Text size="sm">{off?.you ? "You are signed out at once, and only a colleague can switch it on again." : "Their console, and every assistant they connected, stops at once. What they did keeps their name."}</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOff(null)}>
              Keep it on
            </Button>
            <Button
              color="red"
              loading={busy}
              onClick={() => off && void act(() => done(api.POST("/owner/team/{owner_id}/off", of(off))), [`${off.name}'s account is off`, "Everything they had open has ended."]).then((ok) => ok && setOff(null))}
            >
              Switch off
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

/** One's own password, for the one they have. Every other browser is signed out. */
export function OwnPassword({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <Modal opened={opened} onClose={onClose} title="Change your password">
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          const error = await changePassword(current, password);
          setBusy(false);
          if (error) return notifyError(error);
          setCurrent("");
          setPassword("");
          notifyInfo("Password changed", "Every other browser was signed out.");
          onClose();
        }}
      >
        <Stack>
          <PasswordInput label="Current password" autoComplete="current-password" required value={current} onChange={(e) => setCurrent(e.currentTarget.value)} />
          <PasswordInput label="New password" description="At least 12 characters." autoComplete="new-password" required minLength={12} value={password} onChange={(e) => setPassword(e.currentTarget.value)} />
          <Group justify="flex-end">
            <Button type="submit" loading={busy}>
              Change password
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
}

/** `/forgot`: the answer is the same for an address nobody has. */
export function ForgotPassword() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  return (
    <AuthCard title="Set a new password" description="For Z-Matrix platform owners.">
      <Stack>
        {sent ? (
          <Text size="sm" role="status">
            If that address has an account, a link is on its way. It works once, for an hour. No mail? A colleague can make you a link on Our team.
          </Text>
        ) : (
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy(true);
              try {
                const { error } = await api.POST("/owner/auth/forgot", { body: { email: email.trim() } });
                if (error) throw new Error(error.detail ?? "Request failed");
                setSent(true);
              } catch (failed) {
                notifyError(reason(failed, "Can't reach Z-Matrix right now. Check your connection and try again."));
              } finally {
                setBusy(false);
              }
            }}
          >
            <Stack>
              <TextInput label="Email" type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.currentTarget.value)} />
              <Button type="submit" loading={busy} fullWidth>
                Send a link
              </Button>
            </Stack>
          </form>
        )}
        <Anchor component={Link} to="/login" size="sm">
          Back to sign in
        </Anchor>
      </Stack>
    </AuthCard>
  );
}

/** `/welcome#<token>`: an invite's or a password mail's link. The token comes after the `#`, which is sent to no server,
 * and leaves the address bar at once. */
export function Welcome() {
  const navigate = useNavigate();
  const queries = useQueryClient();
  const [token] = useState(() => {
    const raw = window.location.hash.slice(1);
    if (raw) window.history.replaceState(window.history.state, "", window.location.pathname);
    return raw;
  });
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<Step | null>(null);
  const go = () => {
    queries.clear();
    navigate("/");
  };
  if (step) {
    return (
      <AuthCard title={step.step === "setup" ? "Set up your second step" : "Your code"} description="Your password is set.">
        <GiveCode step={step} onIn={go} />
        <Anchor component={Link} to="/login" size="sm" mt="md" display="block">
          Start again with your new password
        </Anchor>
      </AuthCard>
    );
  }
  return (
    <AuthCard title="Set your password" description="You'll sign in with your work email and this password.">
      {token ? (
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            const entered = await takeLink(token, password);
            setBusy(false);
            if (entered === null) return go();
            if ("error" in entered) return notifyError(entered.error);
            setStep(entered.step);
          }}
        >
          <Stack>
            <PasswordInput label="New password" description="At least 12 characters." autoComplete="new-password" required minLength={12} value={password} onChange={(e) => setPassword(e.currentTarget.value)} />
            <Button type="submit" loading={busy} fullWidth>
              Set password
            </Button>
          </Stack>
        </form>
      ) : (
        <Stack>
          <Text size="sm">This link isn't complete. Open it again from where you got it.</Text>
          <Anchor component={Link} to="/login" size="sm">
            Sign in
          </Anchor>
        </Stack>
      )}
    </AuthCard>
  );
}
