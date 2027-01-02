import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithZm } from "@zm/ui/test";
import { expect, test } from "vitest";
import { useCodeAgain } from "./SecondStep";

test("two calls that need a code ask one after the other, and both end", async () => {
  const sent: string[] = [];
  function Both() {
    const { run, dialog } = useCodeAgain();
    const start = (name: string) =>
      void run<string>(async (header) => {
        const code = header["X-Owner-Code"];
        return code ? { data: code } : { error: { code: "code_needed", detail: "Your code, please" } };
      }).then((got) => sent.push(`${name}: ${got.error ? got.error.detail : got.data}`));
    return (
      <>
        <button type="button" onClick={() => (start("show"), start("new"))}>
          Both
        </button>
        {dialog}
      </>
    );
  }
  renderWithZm(<Both />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Both" }));
  let dialog = within(await screen.findByRole("dialog", { name: "Your code, once more" }));
  await user.type(dialog.getByLabelText(/^Code/), "111111");
  await user.click(dialog.getByRole("button", { name: "Go on" }));
  await waitFor(() => expect(sent).toEqual(["show: 111111"]));
  dialog = within(await screen.findByRole("dialog", { name: "Your code, once more" }));
  await user.click(dialog.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(sent).toEqual(["show: 111111", "new: Nothing was done: no code was given."]));
});
