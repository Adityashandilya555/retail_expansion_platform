// Issue 734: what a search keeps in the address, on the hook itself. In a page: blocks/case_search/Block.test.tsx.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, expect, test } from "vitest";
import type { SearchSource } from "../library/search/finder";
import { useKept } from "./kept";

afterEach(cleanup);

const vendors = (...ids: [string, string][]): Pick<SearchSource, "fields"> => ({ fields: [{ key: "vendor", label: "Vendor", kind: "choice", options: ids.map(([, name]) => name), ids: new Map(ids) }] });

function Shows({ source }: { source: Pick<SearchSource, "fields"> }) {
  const [state, change] = useKept("", source);
  return (
    <>
      <output>{state.picked.vendor}</output>
      <input value={state.words} onChange={(e) => change((s) => ({ ...s, words: e.target.value }))} />
      <p>{useLocation().search}</p>
    </>
  );
}

test("a picked record goes by its id until a case has it, then by its name, and by another once two share that", async () => {
  const at = (source: Pick<SearchSource, "fields">) => (
    <MemoryRouter initialEntries={["/?f_vendor=9"]}>
      <Shows source={source} />
    </MemoryRouter>
  );
  const { rerender } = render(at(vendors()));
  const said = () => screen.getByRole("status").textContent;
  expect(said()).toBe("9");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "ban" } }); // still being typed as the name comes
  rerender(at(vendors(["9", "Acme"])));
  expect(said()).toBe("Acme");
  rerender(at(vendors(["9", "Acme (9)"], ["7", "Acme (7)"])));
  expect(said()).toBe("Acme (9)");
  await waitFor(() => expect(screen.getByText("?f_vendor=9&q=ban")).toBeDefined());
});
