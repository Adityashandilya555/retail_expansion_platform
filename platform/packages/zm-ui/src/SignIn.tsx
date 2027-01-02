import { Button, Center, Paper, PasswordInput, Stack, Text, TextInput, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useEffect, useState, type ReactNode } from "react";
import { TONE_COLORS } from "./theme";

/** The centred card each sign-in step sits in, in the client app and the owner console (#22). */
export function AuthCard({
  title,
  description,
  brand,
  children,
}: {
  title: ReactNode;
  description?: ReactNode;
  /** The client's logo or generated mark (S3-39), once its workspace code is entered; else Z-Matrix. */
  brand?: ReactNode;
  children: ReactNode;
}) {
  return (
    <Center component="main" mih="100vh" p="md" className="zm-canvas">
      <Paper withBorder radius="md" p="xl" w="100%" maw={400}>
        <Stack gap="lg">
          <Stack gap={4}>
            {brand ?? (
              <Text size="xs" fw={600} c="dimmed" tt="uppercase">
                Z-Matrix
              </Text>
            )}
            <Title order={1} size="h3">
              {title}
            </Title>
            {description && (
              <Text size="sm" c="dimmed">
                {description}
              </Text>
            )}
          </Stack>
          {children}
        </Stack>
      </Paper>
    </Center>
  );
}

let muted = false; // while SignedInElsewhere shows

/** What replaces the page once someone else signed in on this browser in another tab (issue 688). The link loads the
 * app afresh, as them; notifications may name the first person's data, so open ones go and a save that finishes late shows none. */
export function SignedInElsewhere({ href, action }: { href: string; action: string }) {
  useEffect(() => {
    muted = true;
    notifications.clean();
    return () => {
      muted = false;
    };
  }, []);
  return (
    <div role="alert">
      <AuthCard
        title="Someone else signed in"
        description="Another person or workspace signed in on this browser in another tab, so this tab has stopped."
      >
        <Button component="a" href={href} fullWidth>
          {action}
        </Button>
      </AuthCard>
    </div>
  );
}

/** Email + password, sent with Enter or the button; the caller reports a failure with `notifyError`.
 * Email takes focus on arrival, so after the route change a keyboard user starts in the right field. */
export function SignInForm({
  defaultEmail = "",
  pending = false,
  submitLabel = "Sign in",
  onSubmit,
}: {
  /** Filled in, e.g. by the console's "Open the app as" (issue 359). */
  defaultEmail?: string;
  pending?: boolean;
  submitLabel?: string;
  onSubmit: (values: { email: string; password: string }) => void;
}) {
  const [email, setEmail] = useState(defaultEmail);
  const [password, setPassword] = useState("");
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit({ email: email.trim(), password });
      }}
    >
      <Stack>
        <TextInput
          label="Email"
          type="email"
          autoComplete="username"
          required
          autoFocus={!defaultEmail}
          value={email}
          onChange={(e) => setEmail(e.currentTarget.value)}
        />
        <PasswordInput
          label="Password"
          autoComplete="current-password"
          required
          autoFocus={!!defaultEmail}
          value={password}
          onChange={(e) => setPassword(e.currentTarget.value)}
        />
        <Button type="submit" loading={pending} fullWidth>
          {submitLabel}
        </Button>
      </Stack>
    </form>
  );
}

// Mantine's notification close button has no accessible name of its own
const DISMISS = { "aria-label": "Dismiss" };

/** An error the person can act on, as a Mantine notification (inside ZmProvider). */
export function notifyError(message: string) {
  if (muted) return;
  notifications.show({ color: TONE_COLORS.error, title: "Couldn't continue", message, closeButtonProps: DISMISS });
}

/** News that isn't a failure, e.g. "nothing to publish", as a Mantine notification. */
export function notifyInfo(title: string, message: string) {
  if (muted) return;
  notifications.show({ color: TONE_COLORS.neutral, title, message, closeButtonProps: DISMISS });
}
