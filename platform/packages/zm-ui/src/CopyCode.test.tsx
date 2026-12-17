import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { CopyCode } from "./CopyCode";
import { expectNoAxeViolations, renderWithZm } from "./test";

afterEach(() => vi.unstubAllGlobals());

test("the copy icon puts the whole block on the clipboard and says Copied", async () => {
  const writeText = vi.fn(async () => undefined);
  const user = userEvent.setup();
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  renderWithZm(<CopyCode label="Copy the command">{'claude mcp add zmatrix --header "Authorization: Bearer x"'}</CopyCode>);
  expect(screen.getByText(/claude mcp add zmatrix/)).toBeDefined();
  await expectNoAxeViolations();
  await user.click(screen.getByRole("button", { name: "Copy the command" }));
  expect(writeText).toHaveBeenCalledWith('claude mcp add zmatrix --header "Authorization: Bearer x"');
  await waitFor(() => expect(screen.getByRole("button", { name: "Copied" })).toBeDefined());
});

test("a browser that refuses the clipboard says to copy by hand", async () => {
  const user = userEvent.setup();
  Object.defineProperty(navigator, "clipboard", { value: { writeText: vi.fn(async () => Promise.reject(new Error("denied"))) }, configurable: true });
  renderWithZm(<CopyCode>{"npx mcp-remote"}</CopyCode>);
  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect((await screen.findByRole("alert")).textContent).toMatch(/copy it yourself/);
});
