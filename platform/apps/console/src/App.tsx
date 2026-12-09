import { Center, Loader, Menu } from "@mantine/core";
import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppFrame, AuthCard, notifyError, SignInForm, ZmProvider } from "@zm/ui";
import { useState } from "react";
import { BrowserRouter, Navigate, Outlet, Route, Routes, useLocation, useNavigate, useSearchParams } from "react-router";
import { AssistantsPage } from "./Assistants";
import { AuthorizeAssistant } from "./AuthorizeAssistant";
import { ReviewPage, ReviewQueue } from "./ChangeRequests";
import { ClientPage, ClientsList, NewClient } from "./Clients";
import { currentOwner, signIn, signOut } from "./session";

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
  { key: "clients", label: "Clients", to: "/" },
  { key: "change-requests", label: "Change requests", to: "/change-requests" },
  { key: "assistants", label: "AI assistants", to: "/assistants" },
];

function SignedIn({ framed = true }: { framed?: boolean }) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const queries = useQueryClient();
  const owner = useQuery({ queryKey: ["owner"], queryFn: currentOwner });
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
      nav={NAV.map(({ key, label }) => ({ key, label }))}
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
          </Route>
          <Route element={<SignedIn />}>
            <Route path="/" element={<ClientsList />} />
            <Route path="/clients/new" element={<NewClient />} />
            <Route path="/clients/:id" element={<ClientPage />} />
            <Route path="/change-requests" element={<ReviewQueue />} />
            <Route path="/change-requests/:id" element={<ReviewPage />} />
            <Route path="/assistants" element={<AssistantsPage />} />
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
