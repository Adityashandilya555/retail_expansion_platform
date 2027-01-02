// How blocks reach the platform API (#30): the shell provides its signed-in client around the
// pages it draws, and blocks read data through it with TanStack Query.
import { queryOptions } from "@tanstack/react-query";
import type { ApiClient, Problem } from "@zm/api-client";
import { FileApiError, type FileApi, type ZmFormProps } from "@zm/forms";
import { createContext, use } from "react";

export const BlocksApi = createContext<ApiClient | null>(null);

/** The signed-in client; outside the shell it throws, and the block becomes a placeholder. */
export function useBlocksApi(): ApiClient {
  const api = use(BlocksApi);
  if (!api) throw new Error("no API: the shell must wrap its pages in <BlocksApi>");
  return api;
}

/** How often the lists, the case and the step look again while a step of mine is on its way to the next one (issue 747). */
export const SENDING_POLL = 5000;

/** `GET /app/cases/{code}`, as the case page's blocks and its route share it: one request. */
export function caseQuery(api: ApiClient, code: string) {
  return queryOptions({
    queryKey: ["app", "case", code],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/cases/{code}", { params: { path: { code } } });
      if (!data) throw new Error(`GET /app/cases/${code} answered ${response.status}`);
      return data;
    },
  });
}

/** `GET /app/tasks`, as task_inbox and the shell's nav badges (#94) share it: one request per
 * scope and flow. `scope` is the one answered: for someone who leads nobody, `team` falls back to the user's own. */
export function tasksQuery(api: ApiClient, scope: "mine" | "team", flow?: string) {
  return queryOptions({
    queryKey: ["app", "tasks", scope, flow ?? null],
    queryFn: async () => {
      const ask = (s: "mine" | "team") => api.GET("/app/tasks", { params: { query: { scope: s, flow } } });
      let shown = scope;
      let { data, response } = await ask(scope);
      // team tasks are for level 2 and above and whoever a flow's policy names (issues 26, 501), but
      // GET /app/ui sends department pages to every level: for anyone else the page shows the user's own work instead of an error
      if (scope === "team" && response.status === 403) ({ data, response } = await ask((shown = "mine")));
      if (!data) throw new Error(`GET /app/tasks answered ${response.status}`);
      return { scope: shown, rows: data };
    },
    // issue 747: a step on its way leaves the list by itself once it was sent
    refetchInterval: (q) => (q.state.data?.rows.some((t) => t.sending) ? SENDING_POLL : false),
  });
}

/** How a form's document slots reach the API (#51): uploads for one task or one flow's start form, and the case's versions once
 * there is a case. Every failure rejects with the API's status and message. */
export function fileApi(
  api: ApiClient,
  slot: { task_id: string } | { flow: string } | { case: string } | { missing_details: string }, // issue 424: a request's form
  caseCode?: string,
): FileApi {
  const fail = (response: Response, error?: Problem) => new FileApiError(response.status, error?.detail ?? "Something went wrong; try again", error?.code ?? null);
  return {
    async upload(field, file) {
      const { data, error, response } = await api.POST("/app/files/upload", { body: { ...slot, field, name: file.name, size_bytes: file.size } });
      if (!data) throw fail(response, error);
      return data;
    },
    async confirm(fileId) {
      const { data, error, response } = await api.POST("/app/files/{file_id}/confirm", { params: { path: { file_id: fileId } } });
      if (!data) throw fail(response, error);
      return data;
    },
    async url(fileId, attachment) {
      const { data, error, response } = await api.GET("/app/files/{file_id}/download", { params: { path: { file_id: fileId }, query: { attachment } } });
      if (!data) throw fail(response, error);
      return data.url;
    },
    ...(caseCode && {
      async versions(field: string) {
        const { data, error, response } = await api.GET("/app/cases/{code}/files", { params: { path: { code: caseCode }, query: { field } } });
        if (!data) throw fail(response, error);
        return data;
      },
    }),
  };
}

/** The people a `user` field may pick, for one task, one flow's start form, a request for missing details or a correction
 * on a case; `typed` is what the form holds of the case's region (issue 508). */
export function peopleLoader(api: ApiClient, slot: { task_id: string } | { flow: string } | { missing_details: string } | { case_code: string }): NonNullable<ZmFormProps["loadPeople"]> {
  return async (field, typed) => {
    const { data, response } = await api.GET("/app/fields/{field}/people", { params: { path: { field }, query: { ...slot, ...(typed?.length ? { typed } : {}) } } });
    if (!data) throw new Error(`GET /app/fields/${field}/people answered ${response.status}`);
    return data;
  };
}

/** What a lookup (or a list-backed select) may pick on one form (S3-56): `start:<flow>`, or a task's form key with the
 * task's id (the API answers only for a task the user may submit, by its own release: S3-56 review). */
export function picksLoader(api: ApiClient, formKey: string, taskId?: string): NonNullable<ZmFormProps["loadPicks"]> {
  return async (field, q, cursor) => {
    const { data, response } = await api.GET("/app/lookups/{form_key}/{field}", {
      params: { path: { form_key: formKey, field }, query: { q, ...(cursor ? { cursor } : {}), ...(taskId ? { task_id: taskId } : {}) } },
    });
    if (!data) throw new Error(`GET /app/lookups/${formKey}/${field} answered ${response.status}`);
    return data;
  };
}

/** Whether another case holds a unique value on a form being filled (issue 481): a flow's start form, a task, or a request
 * for missing details. */
export function uniqueChecker(api: ApiClient, slot: { task_id: string } | { flow: string } | { missing_details: string }): NonNullable<ZmFormProps["checkUnique"]> {
  return async (values) => {
    const { data, response } = await api.POST("/app/unique-check", { body: { ...slot, values } });
    if (!data) throw new Error(`POST /app/unique-check answered ${response.status}`);
    return data;
  };
}
