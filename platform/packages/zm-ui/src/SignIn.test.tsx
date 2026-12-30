import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, test, vi } from "vitest";
import { AuthCard, notifyError, notifyInfo, SignedInElsewhere, SignInForm } from "./SignIn";
import { expectNoAxeViolations, renderWithZm } from "./test";

function renderCard(onSubmit = vi.fn(), scheme?: "light" | "dark") {
  renderWithZm(
    <AuthCard title="Matrix Retail" description="Sign in with your work email.">
      <SignInForm onSubmit={onSubmit} />
    </AuthCard>,
    { scheme },
  );
  return onSubmit;
}

describe("SignInForm", () => {
  test("is filled and sent with the keyboard only", async () => {
    const onSubmit = renderCard();
    const user = userEvent.setup();
    expect(document.activeElement).toBe(screen.getByLabelText(/Email/)); // focused on arrival
    await user.keyboard(" legal.l1@pilot.demo ");
    await user.tab();
    expect(document.activeElement).toBe(screen.getByLabelText(/Password/));
    await user.keyboard("s3cret{Enter}");
    expect(onSubmit).toHaveBeenCalledWith({ email: "legal.l1@pilot.demo", password: "s3cret" });
  });

  test("names the client and the brand", () => {
    renderCard();
    expect(screen.getByRole("heading", { level: 1, name: "Matrix Retail" })).toBeDefined();
    expect(screen.getByText("Z-Matrix")).toBeDefined();
  });

  test("shows pending on the button", () => {
    renderWithZm(<SignInForm pending onSubmit={vi.fn()} />);
    expect((screen.getByRole("button", { name: /Sign in/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  test.each(["light", "dark"] as const)("has no axe violations (%s)", async (scheme) => {
    renderCard(vi.fn(), scheme);
    await expectNoAxeViolations();
  });
});

test("notifyError shows the message", async () => {
  renderWithZm(<button onClick={() => notifyError("We couldn't find that workspace.")}>go</button>);
  await userEvent.setup().click(screen.getByRole("button", { name: "go" }));
  expect(await screen.findByText("We couldn't find that workspace.")).toBeDefined();
});

/** The app with a notification open, until someone else signs in. */
function Tab() {
  const [stopped, stop] = useState(false);
  if (stopped) return <SignedInElsewhere href="/app" action="Open the app" />;
  return (
    <>
      <button onClick={() => notifyError("MX-0001 can't be sent on.")}>notify</button>
      <button onClick={() => stop(true)}>stop</button>
    </>
  );
}

test.each(["light", "dark"] as const)("someone else signed in: the message is announced, one link, no old notification (%s)", async (scheme) => {
  renderWithZm(<Tab />, { scheme });
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "notify" }));
  await screen.findByText("MX-0001 can't be sent on.");
  await user.click(screen.getByRole("button", { name: "stop" }));
  await waitFor(() => expect(screen.queryByText("MX-0001 can't be sent on.")).toBeNull());
  expect(screen.getByRole("alert").textContent).toContain("so this tab has stopped");
  await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("link", { name: "Open the app" }));
  await expectNoAxeViolations();
});

test("a save that finishes after someone else signed in says nothing; notifications work again once the message is gone", async () => {
  let finish: () => void = () => {};
  const saved = new Promise<void>((resolve) => (finish = resolve)).then(() => {
    notifyInfo("Details saved", "MX-0001 has them now.");
    notifyError("MX-0001 can't be sent on.");
  });
  const { rerender } = renderWithZm(<SignedInElsewhere href="/app" action="Open the app" />);
  await act(async () => {
    finish();
    await saved;
  });
  expect(document.body.textContent).not.toContain("MX-0001");

  rerender(<p>Sign in</p>); // Back, to sign in in this tab
  act(() => notifyInfo("Saved", "MX-0002 has them now."));
  expect(await screen.findByText("MX-0002 has them now.")).toBeDefined();
  expect(document.body.textContent).not.toContain("MX-0001");
});
