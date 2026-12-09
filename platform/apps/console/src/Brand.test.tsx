import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Brand } from "./Brand";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const DRAFT = { workflow: {}, template_key: null, base_version: null, updated_at: "2026-12-09T00:00:00Z", updated_by: null };
const IMAGE = { key: "img-1", alt: "The store", focal: null, url: "/brand/shop/img-1-1600.webp?s", url_small: "/brand/shop/img-1-800.webp?s" };

afterEach(() => vi.unstubAllGlobals());

type Sent = { method: string; path: string; query: string; type: string | null; body: unknown };

function draw(brand: Record<string, unknown>) {
  const sent: Sent[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const url = new URL(r.url);
      const type = r.headers.get("content-type");
      const body = r.method === "PATCH" ? await r.clone().json() : r.method === "GET" ? null : await r.clone().text();
      sent.push({ method: r.method, path: url.pathname, query: url.search, type, body });
      return json(r.method === "GET" ? { seed: "shop", filler_seed: 0, logo_url: null, mark_url: null, images: [], ...brand } : DRAFT);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Brand clientId={CLIENT} clientName="Shop Co" slug="shop" />
    </QueryClientProvider>,
  );
  return sent;
}

const BRAND = `/owner/clients/${CLIENT}/draft/brand`;
const patches = (sent: Sent[]) => sent.filter((s) => s.method === "PATCH").map((s) => s.body);

test("no logo: the generated mark shows, and the owner cycles its pattern", async () => {
  const sent = draw({});
  expect(await screen.findByRole("img", { name: "Generated mark, pattern 1 of 6" })).toBeDefined();
  await expectNoAxeViolations();
  await userEvent.click(screen.getByRole("button", { name: "Try another pattern" }));
  await waitFor(() => expect(sent.find((s) => s.method === "PATCH")?.body).toEqual({ remove: [], filler_seed: 1 }));
});

test("a logo is uploaded as its own bytes and type, and can be removed", async () => {
  const sent = draw({ logo_url: "/brand/shop/logo-a.svg?s" });
  expect(((await screen.findByRole("img", { name: "Shop Co logo" })) as HTMLImageElement).src).toContain("/brand/shop/logo-a.svg");
  const svg = new File(["<svg/>"], "logo.svg", { type: "image/svg+xml" });
  const input = document.querySelectorAll<HTMLInputElement>('input[type="file"]').item(0);
  await userEvent.upload(input, svg);
  await waitFor(() => expect(sent.find((s) => s.method === "PUT")).toMatchObject({ path: `${BRAND}/logo`, type: "image/svg+xml", body: "<svg/>" }));
  await userEvent.click(screen.getByRole("button", { name: "Remove logo" }));
  await waitFor(() => expect(sent.find((s) => s.method === "PATCH")?.body).toEqual({ remove: ["logo"] }));
});

test("an image needs alt text before it can be uploaded", async () => {
  const sent = draw({});
  const upload = await screen.findByRole("button", { name: "Upload image" });
  expect((upload as HTMLButtonElement).disabled).toBe(true);
  await userEvent.type(screen.getByLabelText(/Alt text/), "The new store");
  expect((upload as HTMLButtonElement).disabled).toBe(false);
  const input = document.querySelectorAll<HTMLInputElement>('input[type="file"]').item(2);
  await userEvent.upload(input, new File(["jpg"], "store.jpg", { type: "image/jpeg" }));
  expect(new URLSearchParams(sent.find((s) => s.method === "POST")?.query).get("alt")).toBe("The new store");
  await waitFor(() => expect(sent.find((s) => s.method === "POST")).toMatchObject({ path: `${BRAND}/images`, type: "image/jpeg" }));
});

test("clicking a photo keeps that point in view; alt text and removal save the list", async () => {
  const sent = draw({ images: [IMAGE] });
  const pick = await screen.findByRole("slider", { name: "Focal point of The store" });
  pick.getBoundingClientRect = () => ({ left: 0, top: 0, width: 200, height: 100 }) as DOMRect;
  fireEvent.click(pick, { clientX: 0, clientY: 0, detail: 0 }); // a click the keyboard made: no point
  fireEvent.click(pick, { clientX: 50, clientY: 75, detail: 1 });
  await waitFor(() => expect(patches(sent).at(-1)).toEqual({ remove: [], images: [{ key: "img-1", alt: "The store", focal: { x: 0.25, y: 0.75 } }] }));
  expect(patches(sent)).toHaveLength(1);
  // the keyboard moves it from where it is (the middle, unset)
  fireEvent.keyDown(pick, { key: "ArrowRight" });
  await waitFor(() => expect(patches(sent).at(-1)).toEqual({ remove: [], images: [{ key: "img-1", alt: "The store", focal: { x: 0.55, y: 0.5 } }] }));
  expect(pick.getAttribute("aria-valuetext")).toBe("50% across, 50% down");
  const alt = screen.getByLabelText("Alt text of img-1");
  await userEvent.clear(alt);
  await userEvent.type(alt, "Our store");
  fireEvent.blur(alt);
  await waitFor(() => expect(patches(sent).at(-1)).toEqual({ remove: [], images: [{ key: "img-1", alt: "Our store", focal: null }] }));
  const remove = screen.getByRole("button", { name: "Remove" }) as HTMLButtonElement;
  await waitFor(() => expect(remove.disabled).toBe(false));
  fireEvent.click(remove); // focus stays in the alt field: no second blur save
  await waitFor(() => expect(patches(sent).at(-1)).toEqual({ remove: [], images: [] }));
});
