import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createApiClient, type components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { BlocksApi } from "./api";
import { CommentThread } from "./CommentThread";

type CommentOut = components["schemas"]["CommentOut"];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("S3-52: post a comment with a mention", async () => {
  const posted: unknown[] = [];
  const thread: CommentOut[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const route = `${request.method} ${url.pathname}`;
      if (route === "GET /app/cases/MX-0001/comments") return json(thread);
      if (route === "GET /app/cases/MX-0001/comments/people")
        return json([
          { id: "u-ana", name: "Ana Rao" },
          { id: "u-raj", name: "Raj Nair" },
        ]);
      if (route === "POST /app/cases/MX-0001/comments") {
        const body = (await request.json()) as { body: string; mentions: string[] };
        posted.push(body);
        thread.push({
          id: 1,
          task_id: null,
          task_def_key: null,
          author: "u-ana",
          author_name: "Ana Rao",
          body: body.body,
          mentions: [{ id: "u-raj", name: "Raj Nair" }],
          files: [],
          at: "2026-12-06T09:00:00Z",
          edited_at: null,
        });
        return json(thread[0], 201);
      }
      return json({ type: "about:blank", title: "x", status: 404, detail: "x", request_id: "r", errors: null }, 404);
    }),
  );
  const { container } = renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BlocksApi value={createApiClient("http://api.test")}>
        <CommentThread code="MX-0001" />
      </BlocksApi>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("No comments yet")).toBeDefined();
  const user = userEvent.setup();
  const post = screen.getByRole("button", { name: "Post comment" }) as HTMLButtonElement;
  expect(post.disabled).toBe(true);
  await user.type(screen.getByLabelText("Add a comment"), "Please check the rent");
  await user.click(screen.getByLabelText("Mention people", { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Raj Nair" }));
  await user.click(post);
  expect(await screen.findByText("Please check the rent")).toBeDefined();
  expect(posted).toEqual([{ body: "Please check the rent", mentions: ["u-raj"], file_ids: [] }]);
  expect(screen.getByText("Mentions Raj Nair")).toBeDefined();
  await expectNoAxeViolations(container);
});

test("S3-52: an attachment downloads through the file route", async () => {
  const asked: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const route = `${request.method} ${url.pathname}`;
      if (route === "GET /app/cases/MX-0001/comments")
        return json([
          {
            id: 1,
            task_id: null,
            task_def_key: null,
            author: "u-ana",
            author_name: "Ana Rao",
            body: "See the attached",
            mentions: [],
            files: [{ id: "f1", name: "note.pdf" }],
            at: "2026-12-06T09:00:00Z",
            edited_at: null,
          },
        ]);
      if (route === "GET /app/cases/MX-0001/comments/people") return json([]);
      if (route === "GET /app/files/f1/download") {
        asked.push(url.search);
        return json({ url: "http://storage.test/signed?token=t", expires_at: "2026-12-06T09:01:00Z" });
      }
      return json({ type: "about:blank", title: "x", status: 404, detail: "x", request_id: "r", errors: null }, 404);
    }),
  );
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BlocksApi value={createApiClient("http://api.test")}>
        <CommentThread code="MX-0001" />
      </BlocksApi>
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  const button = await screen.findByRole("button", { name: "Download note.pdf" });
  await user.click(button);
  await vi.waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect((click.mock.contexts[0] as HTMLAnchorElement).href).toBe("http://storage.test/signed?token=t");
  expect(asked).toEqual(["?attachment=true"]);

  vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new TypeError("Failed to fetch")))); // issue 804: no network
  await user.click(button);
  expect(await screen.findByText("Something went wrong. Check your connection and try again.")).toBeDefined();
});
