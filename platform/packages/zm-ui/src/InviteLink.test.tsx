// InviteLink (S3-01): the link, until when it works, the copy button, and axe in light and dark.
import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { timeText } from "./dates";
import { InviteLink } from "./InviteLink";
import { expectNoAxeViolations, renderWithZm } from "./test";

const LINK = "https://app.zm.test/invite/pilot.abc123";
const EXPIRES = "2026-12-04T10:00:00Z";

test("InviteLink shows the link read-only with until when it works, and copies it", async () => {
  const user = userEvent.setup();
  renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed />);
  const until = timeText(EXPIRES);
  const field = screen.getByRole<HTMLInputElement>("textbox", {
    name: "Invite link",
    description: `Works once, until ${until}. We'll email it too; if it doesn't arrive, send them this link.`,
  });
  expect(field.value).toBe(LINK);
  expect(field.readOnly).toBe(true);
  await user.click(screen.getByRole("button", { name: "Copy link" }));
  expect(await navigator.clipboard.readText()).toBe(LINK);
  expect(screen.getByRole("button", { name: "Copied" })).toBeDefined();
});

test("issue 472: with email not set up, InviteLink says the email wasn't sent and offers the link", async () => {
  renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed={false} />);
  expect(screen.getByRole("alert", { name: "The email wasn't sent" }).textContent).toContain("Email isn't set up");
  expect(screen.getByRole("textbox", { name: "Invite link", description: `Works once, until ${timeText(EXPIRES)}.` })).toBeDefined();
  expect(screen.getByRole("button", { name: "Copy link" })).toBeDefined();
  await expectNoAxeViolations();
});

test("issue 472: while nobody knows whether email is set up, InviteLink claims neither", () => {
  renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed={null} />);
  expect(screen.queryByText("The email wasn't sent")).toBeNull();
  expect(screen.queryByText(/We'll email it too/)).toBeNull();
  expect(screen.getByText(/If no email reaches them, send it to them yourself/)).toBeDefined();
});

test("InviteLink says to copy the link by hand when the browser refuses the clipboard", async () => {
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new DOMException("Denied", "NotAllowedError"));
  renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed />);
  await user.click(screen.getByRole("button", { name: "Copy link" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Select the link and copy it yourself");
  expect(screen.getByRole("button", { name: "Copy link" })).toBeDefined(); // never "Copied"
});

test("InviteLink says the same where there is no clipboard at all (plain http)", async () => {
  vi.stubGlobal("navigator", {});
  try {
    renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed />);
    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Select the link and copy it yourself");
  } finally {
    vi.unstubAllGlobals();
  }
});

test.each(["light", "dark"] as const)("InviteLink passes axe (%s)", async (scheme) => {
  renderWithZm(<InviteLink url={LINK} expiresAt={EXPIRES} emailed />, { scheme });
  await expectNoAxeViolations();
});
