import { ActionIcon, AppShell, Avatar, Box, Divider, Group, Indicator, Menu, NavLink, Text, Tooltip, UnstyledButton, useMantineTheme, VisuallyHidden } from "@mantine/core";
import { useLocalStorage } from "@mantine/hooks";
import { PanelLeftClose, PanelLeftOpen, type LucideIcon } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState, type CSSProperties, type MouseEvent, type ReactNode } from "react";
import { AppearanceMenu } from "./AppearanceMenu";
import { useAppBackdrop } from "./backdrop";
import { BrandMark, type BrandLook } from "./Monogram";
import { useViewTransition } from "./motion";
import { CountPill } from "./StatusPill";
import { lookHasMenu } from "./theme";

// the design library's moving backgrounds load only once one is on
const AppBackdrop = lazy(() => import("./AppBackdrop"));
/** Over one, quiet text is a step stronger: it sits on the background's own colour. */
const OVER_BACKDROP = { isolation: "isolate", "--mantine-color-dimmed": "light-dark(var(--mantine-color-gray-7), var(--mantine-color-dark-1))" } as CSSProperties;

export type NavItem = {
  key: string;
  label: string;
  icon?: LucideIcon;
  badge?: number;
  /** The page's address: the item is a link then, so it opens in a new tab too. */
  href?: string;
  /** A group: these are its pages, shown once it opens. It has no page of its own. */
  items?: NavItem[];
};

/** Where the frame gets narrow: the open menu takes most of the page. */
const PHONE = "(max-width: 48em)";

const initial = (name: string) => name.trim().charAt(0).toUpperCase() || "?";

/** The shell frame: 64 px top bar and a 232/72 px collapsible sidebar built from the release's nav. */
export function AppFrame({
  clientName,
  brand,
  nav,
  activeKey,
  onNavigate,
  user,
  userMenu,
  notifications,
  search,
  children,
}: {
  clientName: string;
  /** The client's logo and mark (S3-39); without them, its generated mark. */
  brand?: BrandLook;
  nav: NavItem[];
  activeKey?: string;
  onNavigate?: (key: string) => void;
  user?: { name: string; email?: string };
  /** Menu.Item elements for the account menu (sign out, …). */
  userMenu?: ReactNode;
  /** The bell (S3-33): a button with its own popover, drawn beside the account menu. */
  notifications?: ReactNode;
  /** A search for every page (the kit's slim bar), in the middle of the top bar; on a phone it leaves it. */
  search?: ReactNode;
  children: ReactNode;
}) {
  const [collapsed, setCollapsed] = useLocalStorage({
    key: "zm:sidebar-collapsed",
    // a phone's first visit starts on the 72 px rail: the 232 px sidebar pushes a 375 px page sideways
    defaultValue: window.matchMedia(PHONE).matches,
    getInitialValueInEffect: false,
  });
  const transition = useViewTransition();
  const theme = useMantineTheme();
  const { primaryColor } = theme;
  const backdrop = useAppBackdrop();
  const main = useRef<HTMLElement>(null);
  const go = (key: string) => {
    if (window.matchMedia(PHONE).matches) setCollapsed(true); // the page picked gets the room
    transition(() => onNavigate?.(key)); // the old page cross-fades into the new one (S3-37)
  };

  return (
    // ponytail: breakpoint 0 keeps the rail on phones too; add an overlay drawer if 72 px proves too wide at 375 px.
    <AppShell header={{ height: 64 }} navbar={{ width: collapsed ? 72 : 232, breakpoint: 0 }} padding="lg">
      {/* the first stop for a keyboard: past the menu, which can be twenty stops */}
      <a
        className="zm-skip"
        href="#zm-main"
        onClick={(e) => {
          e.preventDefault(); // the address stays the page's own
          main.current?.focus();
        }}
      >
        Skip to the page
      </a>
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between" wrap="nowrap">
          <Group gap="sm" wrap="nowrap">
            <ActionIcon
              variant="subtle"
              color="gray"
              size="lg"
              aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
              aria-expanded={!collapsed}
              aria-controls="zm-sidebar"
              onClick={() => setCollapsed((c) => !c)}
            >
              {collapsed ? <PanelLeftOpen size={18} strokeWidth={1.5} aria-hidden /> : <PanelLeftClose size={18} strokeWidth={1.5} aria-hidden />}
            </ActionIcon>
            {/* expanded, a logo stands for the name; collapsed (or without one), the square mark and the name */}
            {!collapsed && brand?.logoUrl ? (
              <BrandMark name={clientName} brand={brand} variant="logo" size={28} />
            ) : (
              <>
                <BrandMark name={clientName} brand={brand ?? { seed: clientName }} size={28} decorative />
                <Text fw={650} truncate>
                  {clientName}
                </Text>
              </>
            )}
          </Group>
          {search && (
            <Box flex="0 1 30rem" miw={0} visibleFrom="sm">
              {search}
            </Box>
          )}
          <Group gap="xs" wrap="nowrap">
            <AppearanceMenu />
            {notifications}
            {user && (
              <Menu position="bottom-end" shadow="md">
                <Menu.Target>
                  {/* the initials are decoration; the name is the button's own text, so the label a
                      sighted user reads is in it (WCAG 2.5.3) */}
                  <UnstyledButton>
                    <Avatar name={user.name} color={primaryColor} radius="xl" size="md" aria-hidden />
                    <VisuallyHidden>Account: {user.name}</VisuallyHidden>
                  </UnstyledButton>
                </Menu.Target>
                <Menu.Dropdown>
                  <Menu.Label>{user.email ?? user.name}</Menu.Label>
                  {userMenu}
                </Menu.Dropdown>
              </Menu>
            )}
          </Group>
        </Group>
      </AppShell.Header>

      {/* a look with its own menu colour draws the menu in it (looks.css) */}
      <AppShell.Navbar id="zm-sidebar" aria-label="Main" p="xs" style={{ overflowY: "auto" }} data-zm-menu={lookHasMenu(theme) || undefined}>
        {nav.map((item) =>
          item.items ? (
            <SidebarGroup key={item.key} group={item} items={item.items} activeKey={activeKey} collapsed={collapsed} onGo={go} />
          ) : (
            <SidebarItem key={item.key} item={item} active={item.key === activeKey} collapsed={collapsed} onGo={go} />
          ),
        )}
      </AppShell.Navbar>

      {/* the look's page canvas: its colour and pattern (looks.css, S3-38) */}
      <AppShell.Main ref={main} id="zm-main" tabIndex={-1} className="zm-canvas" style={backdrop ? OVER_BACKDROP : undefined}>
        {backdrop && (
          <Suspense fallback={null}>
            <AppBackdrop {...backdrop} />
          </Suspense>
        )}
        {children}
      </AppShell.Main>
    </AppShell>
  );
}

type Go = (key: string) => void;

/** The item as a link, or a button when it has no address. A new tab or window is the browser's to open. */
function target({ key, href }: NavItem, onGo: Go) {
  if (!href) return { component: "button" as const, type: "button" as const, onClick: () => onGo(key) };
  return {
    component: "a" as const,
    href,
    onClick: (e: MouseEvent) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      onGo(key);
    },
  };
}

function ItemIcon({ item }: { item: NavItem }) {
  const Icon = item.icon;
  return Icon ? <Icon size={18} strokeWidth={1.5} aria-hidden /> : null;
}

/** On the rail an item is its icon alone, in the middle of a row as high as a labelled one. */
const RAIL = { root: { justifyContent: "center", minHeight: 42 }, section: { margin: 0 }, body: { display: "none" } };

/** On the rail: the icon, or the label's first letter, with a dot when something is open there. */
function RailIcon({ item }: { item: NavItem }) {
  return (
    <Indicator disabled={!item.badge} size={8} offset={2} display="flex">
      {item.icon ? <ItemIcon item={item} /> : <Text size="sm">{initial(item.label)}</Text>}
    </Indicator>
  );
}

function SidebarItem({ item, active, collapsed, onGo }: { item: NavItem; active: boolean; collapsed: boolean; onGo: Go }) {
  const count = item.badge ?? 0;
  const ref = useRef<HTMLElement>(null);
  // in a menu longer than the screen, the page that is open is in view
  useEffect(() => {
    if (active) ref.current?.scrollIntoView?.({ block: "nearest" });
  }, [active, collapsed]);
  const link = { ...target(item, onGo), ref: ref as never, active, "aria-current": active ? ("page" as const) : undefined };

  if (!collapsed) {
    return <NavLink {...link} label={item.label} leftSection={<ItemIcon item={item} />} rightSection={count > 0 ? <CountPill>{count}</CountPill> : null} />;
  }
  return (
    <Tooltip label={item.label} position="right" withArrow>
      <NavLink
        {...link}
        aria-label={count > 0 ? `${item.label}, ${count} open` : item.label}
        leftSection={<RailIcon item={item} />}
        styles={RAIL}
      />
    </Tooltip>
  );
}

/** Pages kept out of the way until they are needed: opened in place, or beside the 72 px rail. */
function SidebarGroup({ group, items, activeKey, collapsed, onGo }: { group: NavItem; items: NavItem[]; activeKey?: string; collapsed: boolean; onGo: Go }) {
  const inside = items.some((i) => i.key === activeKey);
  const [opened, setOpened] = useState(inside);
  const [was, setWas] = useState(inside);
  // coming to one of its pages opens it, by whatever link; leaving them doesn't close it
  if (was !== inside) {
    setWas(inside);
    if (inside) setOpened(true);
  }
  const [beside, setBeside] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  // opened near the bottom, its pages would be below the edge with nothing to say so
  const show = () => box.current?.scrollIntoView?.({ block: "nearest" });
  useEffect(() => {
    if (opened && !collapsed) show(); // no animation: they are there at once
  }, [opened, collapsed]);

  return (
    <Box ref={box} onTransitionEnd={(e) => e.propertyName === "height" && opened && show()}>
      <Divider my="xs" />
      {collapsed ? (
        <Menu position="right-start" shadow="md" width={232} opened={beside} onChange={setBeside}>
          <Menu.Target>
            <Tooltip label={group.label} position="right" withArrow disabled={beside}>
              <NavLink component="button" type="button" aria-label={group.label} active={inside} leftSection={<RailIcon item={group} />} styles={RAIL} />
            </Tooltip>
          </Menu.Target>
          <Menu.Dropdown mah="calc(100dvh - 5rem)" style={{ overflowY: "auto" }}>
            <Menu.Label>{group.label}</Menu.Label>
            {items.map((item) => (
              <Menu.Item key={item.key} mih={42} {...target(item, onGo)} leftSection={<ItemIcon item={item} />} aria-current={item.key === activeKey ? "page" : undefined} bg={item.key === activeKey ? "var(--mantine-primary-color-light)" : undefined}>
                {item.label}
              </Menu.Item>
            ))}
          </Menu.Dropdown>
        </Menu>
      ) : (
        <NavLink
          component="button"
          type="button"
          label={group.label}
          leftSection={<ItemIcon item={group} />}
          aria-expanded={opened}
          active={inside && !opened} // closed over the page that is open, it stands for it
          opened={opened}
          onChange={setOpened}
          childrenOffset="md"
        >
          {items.map((item) => (
            <SidebarItem key={item.key} item={item} active={item.key === activeKey} collapsed={false} onGo={onGo} />
          ))}
        </NavLink>
      )}
    </Box>
  );
}
