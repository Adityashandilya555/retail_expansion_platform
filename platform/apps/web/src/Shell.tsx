// The signed-in client app (#27): one shell; the release from `GET /app/ui` decides the nav and
// pages, already filtered to this user's departments by the API.
import { ActionIcon, Alert, Anchor, Box, Button, Center, Group, Indicator, Loader, Menu, Popover, Stack, Switch, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { BlocksApi, PageRenderer, PointAtBlocks, casePageFor, caseQuery, stopSending, tasksQuery } from "@zm/blocks";
import { AppFrame, ZmProvider, iconFor, setLocale } from "@zm/ui";
import { setCaseNouns } from "./nouns";
import { Archive as ArchiveIcon, Bell, Bot, CalendarOff, CircleAlert, FilePen, Gauge, Layers, ListTree, LogOut, UsersRound, Users, Workflow as FlowIcon } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState, type ComponentType } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router";

import { PREVIEW_POLL_MS, useLivePreview } from "./livePreview";
import { applyPreferences, savePreferences } from "./preferences";
import { api, askPreview, brandLook, currentUser, forget, loadUi, previewAsked, signOut, type AppUi, type Me, type Workspace } from "./session";

type PressBlock = typeof import("./pointed").copyName;
const LINKS_MS = 30 * 60_000;
const PreviewBanner = lazy(() => import("./PreviewBanner"));
const Team = lazy(() => import("./Team").then((m) => ({ default: m.Team }))); // a department's lead alone opens it
const PreviewEnded = lazy(() => import("./PreviewEnded"));
const PreviewAt = lazy(() => import("./PreviewAt"));
const PreviewScreen = lazy(() => import("./PreviewScreen")); // a preview's link to one screen (issue 740)
const MissingDetailsPage = lazy(() => import("./MissingDetails")); // #424: a request asked of the user

/** One of the client admin's pages: they share a chunk, loaded when one opens, since most people have none of them. */
function adminPage<P extends object>(pick: (pages: typeof import("./admin")) => ComponentType<P>): ComponentType<P> {
  const Page: ComponentType<P> = lazy(() => import("./admin").then((pages) => ({ default: pick(pages) })));
  return function AdminPage(props: P) {
    return (
      <Suspense fallback={<Loader aria-label="Loading the page" />}>
        <Page {...props} />
      </Suspense>
    );
  };
}
const Archive = adminPage((pages) => pages.Archive);
const Assistants = adminPage((pages) => pages.Assistants);
const Attention = adminPage((pages) => pages.Attention);
const Bulk = adminPage((pages) => pages.Bulk);
const ChangeRequests = adminPage((pages) => pages.ChangeRequests);
const Holidays = adminPage((pages) => pages.Holidays);
const Limits = adminPage((pages) => pages.Limits);
const Import = adminPage((pages) => pages.Import);
const Lists = adminPage((pages) => pages.Lists);
const MyAttention = adminPage((pages) => pages.MyAttention);
const People = adminPage((pages) => pages.People);
const Workflow = adminPage((pages) => pages.Workflow);

// the client admin's pages (S2-23, S2-24a), whatever the release holds
const ATTENTION = "admin/attention";
const PEOPLE = "admin/people";
const WORKFLOW = "admin/workflow";
const CHANGES = "admin/change-requests";
const ASSISTANTS = "admin/assistants";
const LISTS = "admin/lists";
const HOLIDAYS = "admin/holidays";
const LIMITS = "admin/limits";
const BULK = "admin/bulk";
const IMPORT = "admin/import";
// everyone's own (issue 720); the client admin's page shows it above theirs
const MY_ATTENTION = "needs-attention"; // a page's key has no "-": no client page is hidden by it
const MY_ATTENTION_NAV = { key: MY_ATTENTION, label: "Needs attention", icon: CircleAlert };
// the lead's page (S3-34): level 2 and above anywhere
const TEAM = "team";
const TEAM_NAV = { key: TEAM, label: "Team", icon: UsersRound };
// issue 555: whoever some flow lets archive or restore cases, as `GET /app/ui` says (client admins by default)
const ARCHIVE = "admin/archive";
const ARCHIVE_NAV = { key: ARCHIVE, label: "Archive", icon: ArchiveIcon };
const ADMIN_NAV = [
  { key: ATTENTION, label: "Needs attention", icon: CircleAlert },
  { key: PEOPLE, label: "People", icon: Users },
  { key: LISTS, label: "Lists", icon: ListTree },
  { key: HOLIDAYS, label: "Holidays", icon: CalendarOff },
  { key: LIMITS, label: "Limits", icon: Gauge },
  { key: BULK, label: "Bulk actions", icon: Layers },
  { key: IMPORT, label: "Import", icon: ListTree },
  { key: WORKFLOW, label: "Workflow", icon: FlowIcon },
  { key: CHANGES, label: "Change requests", icon: FilePen },
  { key: ASSISTANTS, label: "AI assistants", icon: Bot },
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
function PageRoute({ ui, pageKey, preview = false }: { ui: AppUi; pageKey: string | undefined; preview?: boolean }) {
  const page = ui.pages.find((p) => p.key === pageKey && p.layout !== "case");
  const label = ui.nav.find((n) => n.page === pageKey)?.label ?? pageKey;
  const [drawn, setDrawn] = useState({ key: pageKey, label, shown: Boolean(page) });
  if (page && (drawn.key !== pageKey || drawn.label !== label || !drawn.shown)) setDrawn({ key: pageKey, label, shown: true });
  // an edit took away the page a preview is on (issue 740): the first page, which says so
  if (preview && !page && drawn.shown && drawn.key === pageKey && ui.nav.length > 0) return <Navigate to="/app" replace state={{ gone: drawn.label }} />;
  return page ? <PageRenderer key={page.key} page={page} ui={ui} /> : <NotFound />;
}

/** `MX-{seq:4}` → /^MX-\d{4,}$/: the shell finds a case's flow from its code. */
function codePattern(pattern: string): RegExp {
  const parts = pattern.split(/\{seq:(\d)\}/);
  const source = parts.map((part, i) => (i % 2 ? `\\d{${part},}` : part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  return new RegExp(`^${source.join("")}$`);
}

/** `/app/cases/:code`: the release's `case` page for the case's flow, or the built-in one (`casePageFor`).
 * A link may hold the case's business code (issue 482), such as `/app/cases/CA-101`: the API knows the case, whose own link
 * it goes to. No path of the API can hold a code with a slash (`CA/101`), so that one is asked for on its own first. */
function CaseRoute({ ui }: { ui: AppUi }) {
  const { code = "" } = useParams();
  const { search, hash } = useLocation();
  const slashed = code.includes("/");
  const link = useQuery({
    queryKey: ["app", "case-code", code],
    enabled: slashed,
    queryFn: async () => {
      const { data, response } = await api.GET("/app/case-code", { params: { query: { code } } });
      if (!data) throw new Error(`GET /app/case-code answered ${response.status}`);
      return data;
    },
  });
  const found = useQuery({ ...caseQuery(api, code), enabled: !slashed }); // the same request as the page's blocks
  const own = slashed ? link.data?.code : found.data?.code;
  if (own !== undefined && own !== code) return <Navigate replace to={{ pathname: `/app/cases/${encodeURIComponent(own)}`, search, hash }} />;
  if (slashed) return link.isPending ? <Loader aria-label="Loading the case" /> : <NotFound />;
  // until the case is here, the first flow whose pattern its code matches
  const flow = ui.flows.find((f) => f.key === found.data?.flow) ?? ui.flows.find((f) => codePattern(f.case_code).test(code));
  if (!flow) return found.isPending ? <Loader aria-label="Loading the case" /> : <NotFound />;
  const page = casePageFor(ui.pages, flow.key);
  return <PageRenderer key={code} page={page} ui={ui} />;
}

const BELL_POLL_MS = 60_000;
/** The bell says what is new within a minute; this only keeps the count right, and not each time the tab is looked at. */
const ATTENTION_POLL_MS = 5 * 60_000;

/** The bell (S3-33): the unread count, polled every minute; opened, the last 50 with a link each,
 * "Mark all read" and the switch for notification mail. Preview sessions have none. */
function NotificationsBell({ me }: { me: Me }) {
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const count = useQuery({
    queryKey: ["notifications", "count"],
    queryFn: async () => (await api.GET("/app/notifications/count")).data?.unread ?? 0,
    refetchInterval: BELL_POLL_MS,
    retry: false,
  });
  const list = useQuery({
    queryKey: ["notifications", "list"],
    queryFn: async () => (await api.GET("/app/notifications")).data ?? [],
    enabled: opened,
  });
  const unread = count.data ?? 0;
  const refresh = () => queries.invalidateQueries({ queryKey: ["notifications"] });
  const markAllRead = async () => {
    await api.POST("/app/notifications/read", { body: { ids: null } });
    await refresh();
  };
  const emailOn = me.preferences.email_notifications !== "off";
  return (
    <Popover opened={opened} onChange={setOpened} position="bottom-end" width={360} shadow="md" withArrow>
      {/* around the button, which would cut the count off at its edge */}
      <Indicator label={unread > 99 ? "99+" : unread} disabled={unread === 0} size={16} offset={5}>
        <Popover.Target>
          <ActionIcon
            variant="subtle"
            color="gray"
            size="lg"
            aria-label={unread > 0 ? `Notifications, ${unread} unread` : "Notifications"}
            onClick={() => setOpened((o) => !o)} // a controlled popover doesn't toggle itself
          >
            <Bell size={18} strokeWidth={1.5} aria-hidden />
          </ActionIcon>
        </Popover.Target>
      </Indicator>
      <Popover.Dropdown>
        <Stack gap="xs">
          <Group justify="space-between">
            <Text fw={600}>Notifications</Text>
            <Button variant="subtle" size="compact-sm" disabled={unread === 0} onClick={() => void markAllRead()}>
              Mark all read
            </Button>
          </Group>
          {list.data?.length === 0 && <Text c="dimmed" size="sm">Nothing yet.</Text>}
          {list.data?.map((n) => (
            <Anchor
              key={n.id}
              component={Link}
              to={n.link}
              size="sm"
              fw={n.read ? 400 : 600}
              onClick={() => {
                setOpened(false);
                void api.POST("/app/notifications/read", { body: { ids: [n.id] } }).then(refresh);
              }}
            >
              {n.title}
            </Anchor>
          ))}
          <Switch
            label="Email me about these"
            checked={emailOn}
            onChange={(e) => {
              void api
                .PUT("/app/me/preferences", { body: { email_notifications: e.currentTarget.checked ? "on" : "off" } })
                .then(() => queries.invalidateQueries({ queryKey: ["me"] }));
            }}
          />
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}

function Screen({ label }: { label: string }) {
  return (
    <Center mih="100vh">
      <Loader aria-label={label} />
    </Center>
  );
}

/** The client's square mark as the tab's icon (S3-39), while the shell is open. */
function useFavicon(href: string | null | undefined) {
  useEffect(() => {
    if (!href) return;
    const link = document.createElement("link");
    link.rel = "icon";
    link.href = href;
    document.head.append(link);
    return () => link.remove();
  }, [href]);
}

export function Shell({ workspace }: { workspace: Workspace | null }) {
  const navigate = useNavigate();
  const queries = useQueryClient();
  // the preview studio's look (S3-42): this preview's only, never saved
  const [previewLook, setPreviewLook] = useState(() => previewAsked().look);
  const live = useLivePreview();
  const gone = (useLocation().state as { gone?: string } | null)?.gone;
  const [naming, setNaming] = useState<{ press: PressBlock } | null>(null); // a preview shows each block's name, to point at one (issue 740)
  const me = useQuery({
    queryKey: ["me"],
    queryFn: () => currentUser().then((user) => (user?.preview ? user : applyPreferences(user))),
    // a preview opened on a draft that can't be drawn yet waits for the next good edit
    refetchInterval: (q) => (live && q.state.status === "error" ? PREVIEW_POLL_MS : false),
  });
  const signedAt = useRef(0); // when the logo and photo links in use were signed
  const ui = useQuery({
    queryKey: ["ui"],
    queryFn: async () => {
      const next = await loadUi();
      const had = queries.getQueryData<AppUi | null>(["ui"]);
      const [was, now] = [had?.release.digest, next?.release.digest];
      // the same draft isn't drawn again for links signed anew, until those it has are half an hour old: they last an hour
      if (had && now && was === now && Date.now() - signedAt.current < LINKS_MS) return had;
      signedAt.current = Date.now();
      // an edit may change what any block reads: the cases, a step's form, who may be previewed
      if (was && now && was !== now) void queries.invalidateQueries({ predicate: (q) => q.queryKey[0] !== "ui" });
      return next;
    },
    enabled: Boolean(me.data),
    refetchInterval: live ? PREVIEW_POLL_MS : false, // only a preview asks by itself, and only while on screen
  });
  // the nav's count badges (#94); the same request as a `mine` task_inbox, so Home shares it
  const mine = useQuery({ ...tasksQuery(api, "mine"), enabled: Boolean(ui.data) });
  // the admin's count of stuck cases (#245), polled like the bell: nobody else hears of them
  const stuck = useQuery({
    queryKey: ["app", "admin", "attention"],
    queryFn: async () => {
      const { data } = await api.GET("/app/admin/attention");
      if (!data) throw new Error("attention");
      return data;
    },
    enabled: Boolean(me.data?.is_client_admin && !me.data.preview),
    refetchInterval: BELL_POLL_MS,
  });
  // the requests that wait for this person's decision (issue 720); their own steps are on Home
  const waiting = useQuery({
    queryKey: ["app", "attention", "count"],
    queryFn: async () => {
      const { data } = await api.GET("/app/attention/count");
      if (!data) throw new Error("attention");
      return data;
    },
    enabled: Boolean(ui.data && me.data && !me.data.preview), // nothing runs before the first publish
    refetchInterval: ATTENTION_POLL_MS,
    staleTime: ATTENTION_POLL_MS,
  });
  const due = waiting.data?.decide;
  const person = me.data?.id;
  useEffect(() => () => stopSending(api), [person]); // what this person was sending never goes as the next one's
  const path = useParams()["*"] ?? "";
  const section = path.split("/")[0] || undefined;
  const brand = brandLook(ui.data?.client.brand) ?? brandLook(workspace?.brand);
  useFavicon(brand?.markUrl);

  if (live?.status === "ended")
    return (
      <Suspense fallback={null}>
        <PreviewEnded />
      </Suspense>
    );
  if (me.data === null && !live) return <Navigate to="/" replace />;
  // a preview (#42) is nobody: it keeps no appearance of its own and saves none
  const userId = me.data?.preview ? undefined : me.data?.id;
  const look = ui.data?.client ?? workspace ?? undefined;
  let body;
  // not when only reading it again failed: a form may be open
  if (me.isError && !me.data) {
    body = (
      <Center mih="100vh">
        <Stack align="center">
          <Text>{live ? "This draft can't be shown yet. It opens here once it can." : "Can't reach Z-Matrix right now."}</Text>
          {live && (
            <Text size="sm" role="status">
              {me.error.message}
            </Text>
          )}
          <Button onClick={() => void me.refetch()}>Retry</Button>
        </Stack>
      </Center>
    );
  } else if (!me.data || ui.isPending) {
    body = <Screen label="Loading your workspace" />;
  } else {
    const release = ui.data;
    // how this client writes money and dates and names its cases, before any page draws with them
    setLocale(release?.locale);
    setCaseNouns(release?.flows);
    const home = release?.nav[0]?.page;
    const admin = me.data.is_client_admin;
    const lead = !me.data.preview && me.data.leads;
    // a department page's badge: the user's open tasks whose stage is in that department
    const department = (flow: string, stage: string | null) =>
      release?.flows.find((f) => f.key === flow)?.stages.find((s) => s.key === stage)?.department;
    const open = (page: string) => {
      const dept = release?.pages.find((p) => p.key === page)?.department;
      return dept ? mine.data?.rows.filter((t) => department(t.flow, t.stage) === dept).length : undefined;
    };
    // the client's icons, picked by its agent for what each page shows; none: the label's initial when collapsed
    const nav = (release?.nav ?? []).map((n) => ({
      key: n.page,
      label: n.label,
      icon: n.icon ? iconFor(n.icon) : undefined,
      badge: open(n.page),
    }));
    body = (
      <AppFrame
        clientName={release?.client.name ?? me.data.client.name}
        brand={brand ?? { seed: me.data.client.slug }}
        nav={[...nav, ...(admin || !release || me.data.preview ? [] : [{ ...MY_ATTENTION_NAV, badge: due }]), ...(lead ? [TEAM_NAV] : []), ...(release?.archive ? [ARCHIVE_NAV] : []), ...(admin ? ADMIN_NAV.map((n) => (n.key === ATTENTION ? { ...n, badge: stuck.data && stuck.data.length + (due ?? 0) } : n)) : [])]}
        activeKey={admin && path === MY_ATTENTION ? ATTENTION : path === TEAM || path === ARCHIVE || ADMIN_NAV.some((n) => n.key === path) ? path : (section ?? home)}
        onNavigate={(key) => navigate(`/app/${key}`)}
        user={{ name: me.data.name, email: me.data.email }}
        notifications={me.data.preview ? undefined : <NotificationsBell me={me.data} />}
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
        {me.data.preview_as && (
          // the page's own heading starts below the banner, not against it (design QA, S2-19)
          <Box mb="lg">
            <Suspense fallback={null}>
              <PreviewBanner
                studio={me.data.preview_as}
                clientName={me.data.client.name}
                look={previewLook}
                problem={live?.problem ?? null}
                gone={gone}
                naming={naming !== null}
                onNaming={(press) => setNaming(press && { press })}
                onLook={setPreviewLook}
                onAsk={(change) => {
                  askPreview(change);
                  void queries.resetQueries(); // every read again, as the new persona or release
                }}
              />
            </Suspense>
          </Box>
        )}
        {lead && path === TEAM ? (
          <BlocksApi value={api}>
            <Suspense fallback={<Loader aria-label="Loading the page" />}><Team /></Suspense>
          </BlocksApi>
        ) : release?.archive && path === ARCHIVE ? (
          <BlocksApi value={api}>
            <Archive ui={release} />
          </BlocksApi>
        ) : admin && (path === ATTENTION || path === MY_ATTENTION) ? (
          <Attention />
        ) : !me.data.preview && path === MY_ATTENTION ? (
          <MyAttention />
        ) : admin && path === PEOPLE ? (
          <People selfId={me.data.id} />
        ) : admin && path === LISTS ? (
          <Lists />
        ) : admin && path === HOLIDAYS ? (
          <Holidays />
        ) : admin && path === LIMITS ? (
          <Limits />
        ) : admin && path === BULK && release ? (
          <Bulk ui={release} />
        ) : admin && path === IMPORT ? (
          <Import ui={release ?? null} />
        ) : admin && path === WORKFLOW ? (
          <Workflow />
        ) : admin && path === CHANGES ? (
          <ChangeRequests />
        ) : admin && path === ASSISTANTS ? (
          <Assistants client={me.data.client.slug} />
        ) : me.data.access_pending && !admin && !me.data.preview ? (
          // #332: a release moved their department away; signing in still works
          <Alert title="Your access is being set up, ask your admin">
            Your department or level changed in the latest release. Your admin gives you your new
            place on People, and your pages and tasks appear here.
          </Alert>
        ) : ui.isError && !release ? (
          <Alert color="red" title="Couldn't load this workspace.">
            <Button mt="sm" variant="default" onClick={() => void ui.refetch()}>
              Retry
            </Button>
          </Alert>
        ) : !release ? (
          <Text c="dimmed">Nothing has been published for this workspace yet.</Text>
        ) : (
          <BlocksApi value={api}>
            <PointAtBlocks value={live && naming ? (at) => naming.press(at, release) : null}>
            {live && me.data.preview_as && (
              <Suspense fallback={null}>
                <PreviewAt ui={release} as={me.data.preview_as.persona} home={home} />
              </Suspense>
            )}
            <Routes>
              <Route index element={<PageRoute ui={release} pageKey={home} />} />
              {live && (
                <Route
                  path="open/:kind/:key"
                  element={
                    <Suspense fallback={null}>
                      <PreviewScreen ui={release} />
                    </Suspense>
                  }
                />
              )}
              <Route path="cases/:code" element={<CaseRoute ui={release} />} />
              <Route
                path="missing-details/:id"
                element={
                  <Suspense fallback={null}>
                    <MissingDetailsPage />
                  </Suspense>
                }
              />
              <Route path=":page" element={<PageRoute ui={release} pageKey={section} preview={Boolean(live)} />} />
              <Route path="*" element={<NotFound />} />
            </Routes>
            </PointAtBlocks>
          </BlocksApi>
        )}
      </AppFrame>
    );
  }
  return (
    <ZmProvider
      client={look}
      look={me.data?.preview ? previewLook : undefined}
      userId={userId}
      onAppearanceChange={userId ? (change) => void savePreferences(userId, change) : undefined}
    >
      {body}
    </ZmProvider>
  );
}
