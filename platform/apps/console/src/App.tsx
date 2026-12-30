import { Center, Loader, Menu } from "@mantine/core";
import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppFrame, AuthCard, notifyError, SignedInElsewhere, SignInForm, ZmProvider } from "@zm/ui";
import { Bot, Building2, FilePen, UserPlus } from "lucide-react";
import { useEffect, useState, useSyncExternalStore } from "react";
import { BrowserRouter, Navigate, Outlet, Route, Routes, useLocation, useNavigate, useSearchParams } from "react-router";
import { AssistantsPage } from "./Assistants";
import { AuthorizeAssistant } from "./AuthorizeAssistant";
import { ReviewPage, ReviewQueue } from "./ChangeRequests";
import { ClientPage, ClientsList, NewClient } from "./Clients";
import { api, currentOwner, must, signIn, signOut, tabStopped, watchStopped } from "./session";
import { SignupLists, SignupPreview } from "./SignupPage";

/** Where sign-in returns to: a path in the console only, never another site. */
const inside = (next: string | null) => (next?.startsWith("/") && !next.startsWith("//") && !next.startsWith("/\\") ? next : "/");

/** `/login`: platform owners only (#22); back to `next` after (an assistant's sign-in, S3-06). */
function Login() {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const queries = useQueryClient();
  const [pending, setPending] = useState(false);
  return (
    <AuthCard title="Owner console" description="For Z-Matrix platform owners.">
      <SignInForm
        pending={pending}
        onSubmit={async ({ email, password }) => {
          setPending(true);
          const error = await signIn(email, password);
          setPending(false);
          if (error) return notifyError(error);
          queries.clear(); // e.g. a "signed out" answer cached by an earlier visit
          navigate(inside(search.get("next")));
        }}
      />
    </AuthCard>
  );
}

/** Everything behind sign-in (silently from the refresh cookie after a reload), in the app frame. */
const NAV = [
  { key: "clients", label: "Clients", to: "/", icon: Building2 },
  { key: "change-requests", label: "Change requests", to: "/change-requests", icon: FilePen },
  { key: "assistants", label: "AI assistants", to: "/assistants", icon: Bot },
  { key: "signup-page", label: "Sign-up page", to: "/signup-page", icon: UserPlus },
];

/** The console, until another owner signs in on this browser in another tab (#688): then nothing of this one's stays. */
function SignedIn({ framed }: { framed?: boolean }) {
  const queries = useQueryClient();
  const stopped = useSyncExternalStore(watchStopped, tabStopped);
  useEffect(() => {
    if (stopped) queries.clear();
  }, [stopped, queries]);
  return stopped ? <SignedInElsewhere href="/" action="Open the console" /> : <SignedInConsole framed={framed} />;
}

function SignedInConsole({ framed = true }: { framed?: boolean }) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const queries = useQueryClient();
  const owner = useQuery({ queryKey: ["owner"], queryFn: currentOwner });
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
        <Loader aria-label="Signing in" />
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
        <Menu.Item
          onClick={async () => {
            await signOut();
            queries.clear();
            navigate("/login");
          }}
        >
          Sign out
        </Menu.Item>
      }
    >
      <Outlet />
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
