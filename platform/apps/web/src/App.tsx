import { Anchor, Button, PasswordInput, Stack, Text, TextInput } from "@mantine/core";
import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { AuthCard, BrandMark, notifyError, SignInForm, ZmProvider } from "@zm/ui";
import { useEffect, useState } from "react";
import { BrowserRouter, Link, Navigate, Outlet, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from "react-router";
import { acceptInvite, brandLook, findWorkspace, forgotPassword, savedWorkspace, signIn, previewAskFrom, startPreview, type Workspace } from "./session";
import { Shell } from "./Shell";

/** `/`: the workspace code. `?workspace=<code>&email=<email>` (the console's "Open the app as", #359) goes on to
 * the sign-in at once, with the email filled in. */
function Landing({ onWorkspace }: { onWorkspace: (w: Workspace) => void }) {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [code, setCode] = useState(params.get("workspace") ?? "");
  const [pending, setPending] = useState(false);

  async function go(value: string) {
    const found = await findWorkspace(value.trim());
    if (!found.ok) return notifyError(found.message);
    onWorkspace(found.value);
    navigate("/login", { state: { email: params.get("email") ?? "" } });
  }

  const given = params.get("workspace");
  useEffect(() => {
    if (given) void go(given);
  }, [given]); // eslint-disable-line react-hooks/exhaustive-deps -- once per link

  return (
    <AuthCard title="Sign in to your workspace" description="Enter the workspace code your organisation gave you.">
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setPending(true);
          await go(code);
          setPending(false);
        }}
      >
        <Stack>
          <TextInput
            label="Workspace code"
            required
            autoFocus
            autoComplete="organization"
            value={code}
            onChange={(e) => setCode(e.currentTarget.value)}
          />
          <Button type="submit" loading={pending} fullWidth>
            Continue
          </Button>
        </Stack>
      </form>
    </AuthCard>
  );
}

/** `/login`: email and password, on the client's look. */
function Login({ workspace }: { workspace: Workspace | null }) {
  const navigate = useNavigate();
  const email = (useLocation().state as { email?: string } | null)?.email;
  const queries = useQueryClient();
  const [pending, setPending] = useState(false);
  if (!workspace) return <Navigate to="/" replace />;
  return (
    <AuthCard
      title={workspace.client_name}
      description="Sign in with your work email."
      // the client's logo (else its generated mark) shows only once its code was entered (S3-39)
      brand={<BrandMark name={workspace.client_name} variant="logo" size={40} brand={brandLook(workspace.brand) ?? { seed: workspace.code }} />}
    >
      <SignInForm
        defaultEmail={email}
        pending={pending}
        onSubmit={async ({ email, password }) => {
          setPending(true);
          const done = await signIn(workspace.code, email, password);
          setPending(false);
          if (!done.ok) return notifyError(done.message);
          queries.clear(); // e.g. a "signed out" answer cached by an earlier visit to /app
          navigate("/app");
        }}
      />
      <Anchor component={Link} to="/forgot" size="sm">
        Forgot password?
      </Anchor>
      <Anchor component={Link} to="/" size="sm">
        Use a different workspace
      </Anchor>
    </AuthCard>
  );
}

/** `/forgot` (issue 711): emails a link to choose a new password. The answer never says whether the
 * email has an account. */
function Forgot({ workspace }: { workspace: Workspace | null }) {
  const [email, setEmail] = useState("");
  const [pending, setPending] = useState(false);
  const [answer, setAnswer] = useState<string | null>(null);
  if (!workspace) return <Navigate to="/" replace />;
  return (
    <AuthCard title="Forgot your password?" description="We'll email you a link to choose a new one.">
      {answer ? (
        <Text size="sm" role="status">
          {answer}
        </Text>
      ) : (
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setPending(true);
            const done = await forgotPassword(workspace.code, email.trim());
            setPending(false);
            if (!done.ok) return notifyError(done.message);
            setAnswer(done.value);
          }}
        >
          <Stack>
            <TextInput
              label="Email"
              type="email"
              autoComplete="username"
              required
              autoFocus
              value={email}
              onChange={(e) => setEmail(e.currentTarget.value)}
            />
            <Button type="submit" loading={pending} fullWidth>
              Email me a link
            </Button>
          </Stack>
        </form>
      )}
      <Anchor component={Link} to="/login" size="sm">
        Back to sign in
      </Anchor>
    </AuthCard>
  );
}

/** `/invite/:token`: the emailed invite (S2-23), and `/password/:token`: an active person's link to
 * choose a new password (`again`, issue 711). Setting a password signs the person in. */
function AcceptInvite({ again = false }: { again?: boolean }) {
  const { token = "" } = useParams();
  const navigate = useNavigate();
  const queries = useQueryClient();
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  return (
    <AuthCard title={again ? "Choose a new password" : "Set your password"} description="You'll sign in with your work email and this password.">
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setPending(true);
          const done = await acceptInvite(token, password);
          setPending(false);
          if (!done.ok) return notifyError(done.message);
          queries.clear();
          navigate("/app");
        }}
      >
        <Stack>
          <PasswordInput
            label="New password"
            description="At least 12 characters."
            autoComplete="new-password"
            required
            autoFocus
            value={password}
            onChange={(e) => setPassword(e.currentTarget.value)}
          />
          <Button type="submit" loading={pending} fullWidth>
            Set password
          </Button>
        </Stack>
      </form>
    </AuthCard>
  );
}

/** `/preview#<token>` (#42): the owner console opens it in a new tab. The token comes in the
 * fragment, which is never sent to a server, and leaves the address bar with the redirect. */
function Preview() {
  const queries = useQueryClient();
  const { hash, search } = useLocation();
  const [started] = useState(() => {
    const token = hash.slice(1);
    if (!token) return false;
    startPreview(token, previewAskFrom(search)); // the compare grid's persona and look (S3-42)
    queries.clear(); // nothing a signed-in user of this tab loaded may show in the preview
    return true;
  });
  return <Navigate to={started ? "/app" : "/"} replace />;
}

/** The client app's routes, inside a router (BrowserRouter in the app, MemoryRouter in tests). */
export function ClientApp() {
  const [workspace, setWorkspace] = useState(savedWorkspace);
  const [queries] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return (
    <QueryClientProvider client={queries}>
      <Routes>
        {/* Signed out: the workspace's look. Signed in, the shell wears the release's look and the user's own. */}
        <Route
          element={
            <ZmProvider client={workspace ?? undefined}>
              <Outlet />
            </ZmProvider>
          }
        >
          <Route path="/" element={<Landing onWorkspace={setWorkspace} />} />
          <Route path="/login" element={<Login workspace={workspace} />} />
          <Route path="/forgot" element={<Forgot workspace={workspace} />} />
          <Route path="/invite/:token" element={<AcceptInvite />} />
          <Route path="/password/:token" element={<AcceptInvite again />} />
        </Route>
        <Route path="/preview" element={<Preview />} />
        <Route path="/app/*" element={<Shell workspace={workspace} />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </QueryClientProvider>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <ClientApp />
    </BrowserRouter>
  );
}
