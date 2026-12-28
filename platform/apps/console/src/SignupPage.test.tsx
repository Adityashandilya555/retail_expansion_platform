import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { forget } from "./session";

type Logo = { id: number; name: string; logo: string };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const logo = (id: number, name: string): Logo => ({ id, name, logo: `/signup-page/logos/logo-${id}.svg` });

function open(path: string, page: { brands: Logo[]; technologies: Logo[] }) {
  const puts: { url: URL; type: string | null; body: string }[] = [];
  const held: Record<string, Promise<void>> = {};
  /** Keeps back the answers to `method`, worked out when asked, until the function it returns is called. */
  const hold = (method: string) => {
    let answer = () => {};
    held[method] = new Promise((done) => (answer = done));
    return () => answer();
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const url = new URL(r.url);
      if (url.pathname === "/owner/auth/refresh") return json({ access_token: "o1", token_type: "bearer", expires_in: 900 });
      if (url.pathname === "/owner/me") return json({ id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" });
      if (url.pathname === "/owner/change-requests") return json([]);
      if (r.method === "GET" && url.pathname === "/signup-page") return json(page);
      const [, , , kind, id] = url.pathname.split("/") as [string, string, string, "brands" | "technologies", string];
      if (r.method === "DELETE") page = { ...page, [kind]: page[kind].filter((l) => l.id !== Number(id)) };
      if (r.method === "PUT") {
        puts.push({ url, type: r.headers.get("content-type"), body: await r.text() });
        const name = url.searchParams.get("name") ?? "";
        if (name === "Unsafe") return json({ detail: "The SVG contains a script" }, 422);
        page = { ...page, [kind]: [...page[kind].filter((l) => l.name !== name), logo(99, name)] };
      }
      const now = json(page);
      await held[r.method];
      return now;
    }),
  );
  const { container } = render(
    <MemoryRouter initialEntries={[path]}>
      <ConsoleApp />
    </MemoryRouter>,
  );
  return { container, puts, hold };
}

afterEach(() => {
  forget();
  vi.unstubAllGlobals();
});

test("a brand is added with its logo, replaced by its name and removed; the technologies stay as they are", async () => {
  const { container, puts } = open("/signup-page", { brands: [logo(1, "Tea House")], technologies: [logo(2, "Docker"), logo(3, "React")] });
  const user = userEvent.setup();
  const brands = within(await screen.findByRole("region", { name: "Brands we work with" }));
  const file = container.querySelector("input[type=file]") as HTMLInputElement;
  expect((brands.getByRole("button", { name: "Upload logo and add" }) as HTMLButtonElement).disabled).toBe(true); // no name yet

  await user.type(brands.getByLabelText("Brand"), " Bakehouse ");
  await user.upload(file, new File(["<svg/>"], "b.svg", { type: "image/svg+xml" }));
  expect(await brands.findByRole("button", { name: "Remove Bakehouse" })).toBeDefined();
  expect(puts.map((p) => [p.url.pathname, p.url.searchParams.get("name"), p.type, p.body])).toEqual([["/owner/signup-page/brands", "Bakehouse", "image/svg+xml", "<svg/>"]]);
  expect((brands.getByLabelText("Brand") as HTMLInputElement).value).toBe("");

  await user.type(brands.getByLabelText("Brand"), "tea house");
  expect(brands.getByRole("button", { name: "Replace its logo" })).toBeDefined();
  await user.click(brands.getByRole("button", { name: "Remove Tea House" }));
  await waitFor(() => expect(brands.queryByText("Tea House")).toBeNull());
  expect(within(screen.getByRole("region", { name: "Technologies we use" })).getAllByRole("button", { name: /^Remove/ })).toHaveLength(2);
  await expectNoAxeViolations(container);
});

test("a slow answer about one list doesn't undo what was done to the other meanwhile", async () => {
  const { container, hold } = open("/signup-page", { brands: [], technologies: [logo(2, "Docker"), logo(3, "React")] });
  const user = userEvent.setup();
  const answer = hold("PUT");
  const field = (await screen.findByLabelText("Brand")) as HTMLInputElement;
  await user.type(field, "Bakehouse");
  await user.upload(container.querySelector("input[type=file]") as HTMLInputElement, new File(["<svg/>"], "b.svg", { type: "image/svg+xml" }));
  await user.click(screen.getByRole("button", { name: "Remove Docker" }));
  await waitFor(() => expect(screen.queryByText("Docker")).toBeNull());
  answer();
  await waitFor(() => expect(field.value).toBe("")); // saved
  expect(screen.getByRole("button", { name: "Remove Bakehouse" })).toBeDefined();
  expect(screen.queryByText("Docker")).toBeNull();
});

test("a refused logo says why and keeps the name", async () => {
  const { container } = open("/signup-page", { brands: [], technologies: [] });
  const user = userEvent.setup();
  const field = await screen.findByLabelText("Brand");
  await user.type(field, "Unsafe");
  await user.upload(container.querySelector("input[type=file]") as HTMLInputElement, new File(["x"], "b.svg", { type: "image/svg+xml" }));
  expect(await screen.findByText("The SVG contains a script")).toBeDefined();
  expect((field as HTMLInputElement).value).toBe("Unsafe");
});

test("the preview is the page itself, with both lists", async () => {
  const { container } = open("/signup-page/preview", { brands: [logo(1, "Tea House")], technologies: [logo(2, "Docker")] });
  expect(await screen.findByRole("heading", { name: "Create your account" })).toBeDefined();
  expect(container.querySelector(".su-brands p")?.textContent).toBe("Brands we work with: Tea House");
  expect(container.querySelector(".su-stop img")?.getAttribute("src")).toBe("http://localhost:8000/signup-page/logos/logo-2.svg");
});
