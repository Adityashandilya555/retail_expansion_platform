// The signed-in client app (#27): one shell; the release from `GET /app/ui` decides the nav and
// pages, already filtered to this user's departments by the API.
import { Alert, Anchor, Box, Button, Center, Loader, Menu, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { BlocksApi, PageRenderer, defaultCasePage, tasksQuery } from "@zm/blocks";
import { AppFrame, Notice, ZmProvider } from "@zm/ui";
import { FilePen, LogOut, UsersRound, Users } from "lucide-react";
import { Link, Navigate, Route, Routes, useNavigate, useParams } from "react-router";
import { ChangeRequests } from "./ChangeRequests";
import { People } from "./People";
import { Team } from "./Team";
import { applyPreferences, savePreferences } from "./preferences";
import { api, currentUser, forget, loadUi, signOut, type AppUi, type Workspace } from "./session";

// the client admin's pages (S2-23, S2-24a), whatever the release holds
const PEOPLE = "admin/people";
const CHANGES = "admin/change-requests";
// the lead's page (S3-34): level 2 and above anywhere
const TEAM = "team";
const TEAM_NAV = { key: TEAM, label: "Team", icon: UsersRound };
const ADMIN_NAV = [
  { key: PEOPLE, label: "People", icon: Users },
  { key: CHANGES, label: "Change requests", icon: FilePen },
];

function NotFound() {
  return (
    <Stack align="flex-start" gap="xs">
      <Title order={1}>Page not found</Title>
      <Text c="dimmed">This page doesn't exist, or it isn't shared with your department.</Text>
      <Anchor component={Link} to="/app">
        Go to your home page
      </Anchor>
    </Stack>
  );
}

/** `/app` (the first nav item's page) and `/app/:page`. Case pages only open on a case. */
function PageRoute({ ui, pageKey }: { ui: AppUi; pageKey: string | undefined }) {
  const page = ui.pages.find((p) => p.key === pageKey && p.layout !== "case");
  return page ? <PageRenderer key={page.key} page={page} ui={ui} /> : <NotFound />;
}

/** `MX-{seq:4}` → /^MX-\d{4,}$/: the shell finds a case's flow from its code. */
function codePattern(pattern: string): RegExp {
  const parts = pattern.split(/\{seq:(\d)\}/);
  const source = parts.map((part, i) => (i % 2 ? `\\d{${part},}` : part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  return new RegExp(`^${source.join("")}$`);
}

/** `/app/cases/:code`: the release's `case` page for the case's flow, or the built-in one. */
function CaseRoute({ ui }: { ui: AppUi }) {
  const { code = "" } = useParams();
  // ponytail: first flow whose pattern matches; read the flow from GET /app/cases/{code} (#91) if two flows share a pattern
  const flow = ui.flows.find((f) => codePattern(f.case_code).test(code));
  if (!flow) return <NotFound />;
  const page = ui.pages.find((p) => p.layout === "case" && p.flow === flow.key) ?? defaultCasePage(flow.key);
  return <PageRenderer key={code} page={page} ui={ui} />;
}

function Screen({ label }: { label: string }) {
  return (
    <Center mih="100vh">
      <Loader aria-label={label} />
    </Center>
  );
}

export function Shell({ workspace }: { workspace: Workspace | null }) {
  const navigate = useNavigate();
  const queries = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: () => currentUser().then((user) => (user?.preview ? user : applyPreferences(user))) });
  const ui = useQuery({ queryKey: ["ui"], queryFn: loadUi, enabled: Boolean(me.data) });
  // the nav's count badges (#94); the same request as a `mine` task_inbox, so Home shares it
  const mine = useQuery({ ...tasksQuery(api, "mine"), enabled: Boolean(ui.data) });
  const path = useParams()["*"] ?? "";
  const section = path.split("/")[0] || undefined;

  if (me.data === null) return <Navigate to="/" replace />;
  // a preview (#42) is nobody: it keeps no appearance of its own and saves none
  const userId = me.data?.preview ? undefined : me.data?.id;
  const look = ui.data?.client ?? workspace ?? undefined;
  let body;
  if (me.isError) {
    body = (
      <Center mih="100vh">
        <Stack align="center">
          <Text>Can't reach Z-Matrix right now.</Text>
          <Button onClick={() => void me.refetch()}>Retry</Button>
        </Stack>
      </Center>
    );
  } else if (!me.data || ui.isPending) {
    body = <Screen label="Loading your workspace" />;
  } else {
    const release = ui.data;
    const home = release?.nav[0]?.page;
    const admin = me.data.is_client_admin;
    const lead = !me.data.preview && me.data.memberships.some((m) => m.level >= 2);
    // a department page's badge: the user's open tasks whose stage is in that department
    const department = (flow: string, stage: string | null) =>
      release?.flows.find((f) => f.key === flow)?.stages.find((s) => s.key === stage)?.department;
    const open = (page: string) => {
      const dept = release?.pages.find((p) => p.key === page)?.department;
      return dept ? mine.data?.rows.filter((t) => department(t.flow, t.stage) === dept).length : undefined;
    };
    const nav = (release?.nav ?? []).map((n) => ({ key: n.page, label: n.label, badge: open(n.page) }));
    body = (
      <AppFrame
        clientName={release?.client.name ?? me.data.client.name}
        nav={[...nav, ...(lead ? [TEAM_NAV] : []), ...(admin ? ADMIN_NAV : [])]}
        activeKey={path === PEOPLE || path === CHANGES || path === TEAM ? path : (section ?? home)}
        onNavigate={(key) => navigate(`/app/${key}`)}
        user={{ name: me.data.name, email: me.data.email }}
        userMenu={
          <Menu.Item
            leftSection={<LogOut size={14} strokeWidth={1.5} aria-hidden />}
            onClick={async () => {
              // a preview (#42) only forgets its token: signing out would revoke the refresh
              // cookie of whoever is signed in to the client app in this browser
              if (me.data?.preview) forget();
              else await signOut();
              queries.clear(); // the next person in this tab must not see this one's data
              navigate("/");
            }}
          >
            {me.data.preview ? "Exit preview" : "Sign out"}
          </Menu.Item>
        }
      >
        {me.data.preview && (
          // the page's own heading starts below the banner, not against it (design QA, S2-19)
          <Box mb="lg">
            <Notice tone="warning" title={`Preview — draft of ${me.data.client.name} as ${me.data.name}`}>
              <Text size="sm">Sample sites and tasks from the draft. Nothing here is live, and nothing can be changed.</Text>
            </Notice>
          </Box>
        )}
        {lead && path === TEAM ? (
          <BlocksApi value={api}>
            <Team />
          </BlocksApi>
        ) : admin && path === PEOPLE ? (
          <People selfId={me.data.id} />
        ) : admin && path === CHANGES ? (
          <ChangeRequests />
        ) : ui.isError ? (
          <Alert color="red" title="Couldn't load this workspace.">
            <Button mt="sm" variant="default" onClick={() => void ui.refetch()}>
              Retry
            </Button>
          </Alert>
        ) : !release ? (
          <Text c="dimmed">Nothing has been published for this workspace yet.</Text>
        ) : (
          <BlocksApi value={api}>
            <Routes>
              <Route index element={<PageRoute ui={release} pageKey={home} />} />
              <Route path="cases/:code" element={<CaseRoute ui={release} />} />
              <Route path=":page" element={<PageRoute ui={release} pageKey={section} />} />
              <Route path="*" element={<NotFound />} />
            </Routes>
          </BlocksApi>
        )}
      </AppFrame>
    );
  }
  return (
    <ZmProvider
      client={look}
      userId={userId}
      onAppearanceChange={userId ? (change) => void savePreferences(userId, change) : undefined}
    >
      {body}
    </ZmProvider>
  );
}
