import { Anchor, Button, Center, Loader, Menu, Stack, Text } from "@mantine/core";
import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppFrame, AuthCard, notifyError, SignInForm, ZmProvider } from "@zm/ui";
import { Bot, Building2, FilePen, UserPlus, Users } from "lucide-react";
import { useState } from "react";
import { BrowserRouter, Link, Navigate, Outlet, Route, Routes, useLocation, useNavigate, useSearchParams } from "react-router";
import { AssistantsPage } from "./Assistants";
import { AuthorizeAssistant } from "./AuthorizeAssistant";
import { ReviewPage, ReviewQueue } from "./ChangeRequests";
import { ClientLog } from "./ClientLog";
import { ClientPage, ClientsList, NewClient } from "./Clients";
import { api, currentOwner, must, signIn, signOut } from "./session";
import { SignupLists, SignupPreview } from "./SignupPage";
import { GiveCode, OwnSecondStep, type Step } from "./SecondStep";
import { ForgotPassword, OwnPassword, TeamPage, Welcome } from "./Team";

/** Where sign-in returns to: a path in the console only, never another site. */
const inside = (next: string | null) => (next?.startsWith("/") && !next.startsWith("//") && !next.startsWith("/\\") ? next : "/");

/** `/login`: platform owners only (#22); back to `next` after (an assistant's sign-in, S3-06). */
function Login() {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const queries = useQueryClient();
  const [pending, setPending] = useState(false);
  const [step, setStep] = useState<Step | null>(null); // the right password: the code is next (issue 727)
  const go = () => {
    queries.clear(); // e.g. a "signed out" answer cached by an earlier visit
    navigate(inside(search.get("next")));
  };
  if (step) {
    return (
      <AuthCard title={step.step === "setup" ? "Set up your second step" : "Your code"} description="For Z-Matrix platform owners.">
        <GiveCode step={step} onIn={go} />
        <Anchor component="button" type="button" size="sm" mt="md" onClick={() => setStep(null)}>
          Start again
        </Anchor>
      </AuthCard>
    );
  }
  return (
    <AuthCard title="Owner console" description="For Z-Matrix platform owners.">
      <SignInForm
        pending={pending}
        onSubmit={async ({ email, password }) => {
          setPending(true);
          const entered = await signIn(email, password);
          setPending(false);
          if (entered === null) return go();
          if ("error" in entered) return notifyError(entered.error);
          setStep(entered.step);
        }}
      />
      <Anchor component={Link} to="/forgot" size="sm" mt="md" display="block">
        Forgot your password?
      </Anchor>
    </AuthCard>
  );
}

/** Everything behind sign-in (silently from the refresh cookie after a reload), in the app frame. */
const NAV = [
  { key: "clients", label: "Clients", to: "/", icon: Building2 },
  { key: "change-requests", label: "Change requests", to: "/change-requests", icon: FilePen },
  { key: "assistants", label: "AI assistants", to: "/assistants", icon: Bot },
  { key: "team", label: "Our team", to: "/team", icon: Users },
  { key: "signup-page", label: "Sign-up page", to: "/signup-page", icon: UserPlus },
];

function SignedIn({ framed = true }: { framed?: boolean }) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const queries = useQueryClient();
  const owner = useQuery({ queryKey: ["owner"], queryFn: currentOwner });
  const [changing, setChanging] = useState<"password" | "step" | null>(null); // of their own account (issue 727)
  // requests nobody has opened yet: the same read as the queue filtered by "Submitted"
  const waiting = useQuery({
    queryKey: ["change-requests", "submitted", ""],
    queryFn: () => must(api.GET("/owner/change-requests", { params: { query: { status: "submitted" } } })),
    enabled: framed && !!owner.data,
  });
  if (owner.data === null) return <Navigate to={pathname === "/" ? "/login" : `/login?next=${encodeURIComponent(pathname + search)}`} replace />;
  if (!owner.data) {
    return (
      <Center mih="100vh">
        {owner.isError ? (
          <Stack align="center">
            <Text>Can't reach Z-Matrix right now.</Text>
            <Button onClick={() => void owner.refetch()}>Retry</Button>
          </Stack>
        ) : (
          <Loader aria-label="Signing in" />
        )}
      </Center>
    );
  }
  if (!framed) return <Outlet />;
  return (
    <AppFrame
      clientName="Z-Matrix owner console"
      nav={NAV.map(({ key, label, icon }) => ({ key, label, icon, badge: key === "change-requests" ? waiting.data?.length : undefined }))}
      activeKey={NAV.find((n) => n.to !== "/" && pathname.startsWith(n.to))?.key ?? "clients"}
      onNavigate={(key) => navigate(NAV.find((n) => n.key === key)?.to ?? "/")}
      user={{ name: owner.data.name, email: owner.data.email }}
      userMenu={
        <>
          <Menu.Item onClick={() => setChanging("password")}>Change password</Menu.Item>
          <Menu.Item onClick={() => setChanging("step")}>Second step</Menu.Item>
          <Menu.Item
            onClick={async () => {
              await signOut();
              queries.clear();
              navigate("/login");
            }}
          >
            Sign out
          </Menu.Item>
        </>
      }
    >
      <Outlet />
      <OwnPassword opened={changing === "password"} onClose={() => setChanging(null)} />
      <OwnSecondStep opened={changing === "step"} onClose={() => setChanging(null)} />
    </AppFrame>
  );
}

/** The console's routes, inside a router (BrowserRouter in the app, MemoryRouter in tests). */
export function ConsoleApp() {
  const [queries] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return (
    <QueryClientProvider client={queries}>
      <ZmProvider>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/forgot" element={<ForgotPassword />} />
          <Route path="/welcome" element={<Welcome />} />
          <Route element={<SignedIn framed={false} />}>
            <Route path="/assistants/authorize" element={<AuthorizeAssistant />} />
            <Route path="/signup-page/preview" element={<SignupPreview />} />
          </Route>
          <Route element={<SignedIn />}>
            <Route path="/" element={<ClientsList />} />
            <Route path="/clients/new" element={<NewClient />} />
            <Route path="/clients/:id" element={<ClientPage />} />
            <Route path="/change-requests" element={<ReviewQueue />} />
            <Route path="/change-requests/:id" element={<ReviewPage />} />
            <Route path="/assistants" element={<AssistantsPage />} />
            <Route path="/team" element={<TeamPage />} />
            <Route path="/team/log" element={<ClientLog />} />
            <Route path="/signup-page" element={<SignupLists />} />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </ZmProvider>
    </QueryClientProvider>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <ConsoleApp />
    </BrowserRouter>
  );
}
