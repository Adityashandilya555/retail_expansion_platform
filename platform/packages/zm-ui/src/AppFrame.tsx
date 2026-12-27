import { ActionIcon, AppShell, Avatar, Box, Group, Indicator, Menu, NavLink, Text, Tooltip, UnstyledButton, useMantineTheme, VisuallyHidden } from "@mantine/core";
import { useLocalStorage } from "@mantine/hooks";
import { PanelLeftClose, PanelLeftOpen, type LucideIcon } from "lucide-react";
import { lazy, Suspense, type CSSProperties, type ReactNode } from "react";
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

export type NavItem = { key: string; label: string; icon?: LucideIcon; badge?: number };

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
    defaultValue: window.matchMedia("(max-width: 48em)").matches,
    getInitialValueInEffect: false,
  });
  const transition = useViewTransition();
  const theme = useMantineTheme();
  const { primaryColor } = theme;
  const backdrop = useAppBackdrop();

  return (
    // ponytail: breakpoint 0 keeps the rail on phones too; add an overlay drawer if 72 px proves too wide at 375 px.
    <AppShell header={{ height: 64 }} navbar={{ width: collapsed ? 72 : 232, breakpoint: 0 }} padding="lg">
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
      <AppShell.Navbar id="zm-sidebar" aria-label="Main" p="xs" data-zm-menu={lookHasMenu(theme) || undefined}>
        {nav.map((item) => (
          <SidebarItem
            key={item.key}
            item={item}
            active={item.key === activeKey}
            collapsed={collapsed}
            // the old page cross-fades into the new one (S3-37)
            onClick={() => transition(() => onNavigate?.(item.key))}
          />
        ))}
      </AppShell.Navbar>

      {/* the look's page canvas: its colour and pattern (looks.css, S3-38) */}
      <AppShell.Main className="zm-canvas" style={backdrop ? OVER_BACKDROP : undefined}>
        {backdrop && (
          <Suspense fallback={null}>
            <AppBackdrop kind={backdrop} />
          </Suspense>
        )}
        {children}
      </AppShell.Main>
    </AppShell>
  );
}

function SidebarItem({ item, active, collapsed, onClick }: { item: NavItem; active: boolean; collapsed: boolean; onClick: () => void }) {
  const Icon = item.icon;
  const count = item.badge ?? 0;
  const icon = Icon ? <Icon size={18} strokeWidth={1.5} aria-hidden /> : null;

  if (!collapsed) {
    return (
      <NavLink
        component="button"
        type="button"
        label={item.label}
        leftSection={icon}
        rightSection={count > 0 ? <CountPill>{count}</CountPill> : null}
        active={active}
        aria-current={active ? "page" : undefined}
        onClick={onClick}
      />
    );
  }

  return (
    <Tooltip label={item.label} position="right" withArrow>
      <NavLink
        component="button"
        type="button"
        aria-label={count > 0 ? `${item.label}, ${count} open` : item.label}
        leftSection={
          <Indicator disabled={count === 0} size={8} offset={2}>
            {icon ?? <Text size="sm">{initial(item.label)}</Text>}
          </Indicator>
        }
        active={active}
        aria-current={active ? "page" : undefined}
        onClick={onClick}
      />
    </Tooltip>
  );
}
