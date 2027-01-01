import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Inbox, MapPin, Settings2, Users } from "lucide-react";
import { beforeEach, expect, test, vi } from "vitest";
import { AppFrame, type NavItem } from "./AppFrame";
import { expectNoAxeViolations, renderWithZm } from "./test";

const nav: NavItem[] = [
  { key: "home", label: "My work", icon: Inbox, badge: 3 },
  { key: "sites", label: "Sites", icon: MapPin },
];

beforeEach(() => localStorage.clear());

function frame(onNavigate = vi.fn()) {
  return renderWithZm(
    <AppFrame clientName="Matrix Retail" nav={nav} activeKey="home" onNavigate={onNavigate} user={{ name: "Priya Rao" }}>
      <p>Page content</p>
    </AppFrame>,
  );
}

test("shows the client, the nav with counts, the active page and the content", () => {
  frame();
  expect(screen.getByText("Matrix Retail")).toBeDefined();
  const main = screen.getByRole("navigation", { name: "Main" });
  expect(main.textContent).toContain("My work");
  expect(main.textContent).toContain("3");
  expect(screen.getByRole("button", { name: /My work/ }).getAttribute("aria-current")).toBe("page");
  expect(screen.getByText("Page content")).toBeDefined();
});

test("navigates by mouse and keyboard", async () => {
  const user = userEvent.setup();
  const onNavigate = vi.fn();
  frame(onNavigate);
  await user.click(screen.getByRole("button", { name: /Sites/ }));
  expect(onNavigate).toHaveBeenLastCalledWith("sites");
  screen.getByRole("button", { name: /My work/ }).focus();
  await user.keyboard("{Enter}");
  expect(onNavigate).toHaveBeenLastCalledWith("home");
});

test("the sidebar collapses, keeps counts as an accessible label, and remembers it", async () => {
  const user = userEvent.setup();
  const first = frame();
  const toggle = screen.getByRole("button", { name: "Collapse sidebar" });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  await user.click(toggle);
  expect(screen.getByRole("button", { name: "Expand sidebar" }).getAttribute("aria-expanded")).toBe("false");
  expect(screen.getByRole("button", { name: "My work, 3 open" })).toBeDefined();
  first.unmount();
  frame();
  expect(screen.getByRole("button", { name: "Expand sidebar" })).toBeDefined();
});

test("a phone's first visit starts on the rail, so a 375 px page doesn't scroll sideways", () => {
  const wide = window.matchMedia;
  window.matchMedia = (query: string) => ({ ...wide(query), matches: query.includes("max-width") });
  try {
    frame();
  } finally {
    window.matchMedia = wide;
  }
  expect(screen.getByRole("button", { name: "Expand sidebar" }).getAttribute("aria-expanded")).toBe("false");
});

test.each(["light", "dark"] as const)("passes axe in %s", async (scheme) => {
  renderWithZm(
    <AppFrame clientName="Matrix Retail" nav={nav} activeKey="home" user={{ name: "Priya Rao" }}>
      <p>Page content</p>
    </AppFrame>,
    { scheme },
  );
  await expectNoAxeViolations();
});

test("the top bar holds a search only when the page gives one", () => {
  const { unmount } = frame();
  expect(screen.queryByRole("searchbox")).toBeNull();
  unmount();
  renderWithZm(
    <AppFrame clientName="Matrix Retail" nav={nav} activeKey="home" search={<input type="search" aria-label="Search the sites" />}>
      <p>Page content</p>
    </AppFrame>,
  );
  expect(screen.getByRole("banner").contains(screen.getByRole("searchbox", { name: "Search the sites" }))).toBe(true);
});

const grouped: NavItem[] = [
  { key: "home", label: "My work", icon: Inbox, href: "/app/home" },
  { key: "manage", label: "Manage", icon: Settings2, items: [{ key: "people", label: "People", icon: Users, href: "/app/people" }] },
];
const withGroup = (activeKey: string, onNavigate = vi.fn()) => (
  <AppFrame clientName="Matrix Retail" nav={grouped} activeKey={activeKey} onNavigate={onNavigate}>
    <button type="button">On the page</button>
  </AppFrame>
);

test("a group is closed until it is opened, and opens by itself on one of its pages", async () => {
  const { rerender } = renderWithZm(withGroup("home"));
  const group = screen.getByRole("button", { name: "Manage" });
  expect(group.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("link", { name: "People" })).toBeNull();
  rerender(withGroup("people"));
  expect((await screen.findByRole("link", { name: "People" })).getAttribute("aria-current")).toBe("page");
  expect(group.getAttribute("aria-expanded")).toBe("true");
  await userEvent.setup().click(group); // closed over the open page, the group is marked instead
  expect(group.getAttribute("data-active")).toBe("true");
});

test("on the rail, a group opens its pages beside it", async () => {
  localStorage.setItem("zm:sidebar-collapsed", "true");
  const onNavigate = vi.fn();
  renderWithZm(withGroup("home", onNavigate));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Manage" }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "People" }));
  await waitFor(() => expect(onNavigate).toHaveBeenLastCalledWith("people"));
});

test("an item with an address is a link: a plain click stays in the app, one with Cmd is the browser's", () => {
  const onNavigate = vi.fn();
  renderWithZm(withGroup("home", onNavigate));
  const link = screen.getByRole("link", { name: "My work" });
  expect(link.getAttribute("href")).toBe("/app/home");
  expect(fireEvent.click(link, { metaKey: true })).toBe(true); // not prevented: opens a tab
  expect(onNavigate).not.toHaveBeenCalled();
  expect(fireEvent.click(link)).toBe(false);
  expect(onNavigate).toHaveBeenLastCalledWith("home");
});

test("the first stop for a keyboard goes past the menu to the page", async () => {
  const user = userEvent.setup();
  renderWithZm(withGroup("home"));
  await user.tab();
  expect(document.activeElement?.textContent).toBe("Skip to the page");
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(screen.getByRole("main"));
  await user.tab();
  expect(document.activeElement?.textContent).toBe("On the page");
});

test("on a phone, picking a page folds the menu away again", async () => {
  const wide = window.matchMedia;
  localStorage.setItem("zm:sidebar-collapsed", "false");
  window.matchMedia = (query: string) => ({ ...wide(query), matches: query.includes("max-width") });
  try {
    renderWithZm(withGroup("home"));
    fireEvent.click(screen.getByRole("link", { name: "My work" }));
    expect(await screen.findByRole("button", { name: "Expand sidebar" })).toBeDefined();
  } finally {
    window.matchMedia = wide;
  }
});
