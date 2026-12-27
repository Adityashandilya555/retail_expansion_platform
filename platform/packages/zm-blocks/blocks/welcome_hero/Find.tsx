// welcome_hero's `find` (v3): one search bar over everything the user may see. Loaded only for a hero that asks for it.
import { Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { SearchBar, type SearchOption } from "@zm/ui/kit";
import { ClipboardCheck, FileText, UserRound } from "lucide-react";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { cityIn } from "../../library/cards/SiteCard";
import { photoUrl } from "../../library/photos/files";
import { CityPhoto, PhotoFiles } from "../../library/photos/photos";
import { tasksQuery, useBlocksApi } from "../../src/api";
import { businessStatuses, stagesOf, startFieldText, useCases } from "../../src/cases";
import type { AppUi } from "../../src/registry";
import { byUrgency, taskName, taskPath } from "../task_inbox/order";

type Found = SearchOption & { to: string };
const EACH = 3; // of a kind
const WAIT_MS = 250; // after the last key, before the API is asked

/** Finds the cases, tasks, people and documents whose words hold every word typed, as far as the user may see them. Here, in the
 * lists the page has anyway: tasks, and all that the newest cases of `flow` say. By the API (`GET /app/search`): every case of
 * every flow by its name or a code, people and documents. */
export default function Find({ flow, flows }: { flow: AppUi["flows"][number]; flows: AppUi["flows"] }) {
  const api = useBlocksApi();
  const navigate = useNavigate();
  const [words, setWords] = useState("");
  const [asked, setAsked] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setAsked(words.trim().toLowerCase()), WAIT_MS);
    return () => clearTimeout(timer);
  }, [words]);
  const cases = useCases(flow.key);
  const mine = useQuery(tasksQuery(api, "mine"));
  const team = useQuery(tasksQuery(api, "team"));
  const more = useQuery({
    enabled: asked.length > 1,
    queryKey: ["app", "search", asked],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/search", { params: { query: { q: asked, limit: EACH } } });
      if (!data) throw new Error(`GET /app/search answered ${response.status}`);
      return data;
    },
  });

  const parts = words.toLowerCase().split(/\s+/).filter(Boolean);
  const holds = (...said: (string | null | undefined)[]) => {
    const text = said.filter(Boolean).join(" ").toLowerCase();
    return parts.every((p) => text.includes(p));
  };
  const casePath = (code: string) => `/app/cases/${encodeURIComponent(code)}`;
  const stageName = (key: string | null | undefined) => flow.stages.find((s) => s.key === key)?.name;
  const rows = cases.data?.rows ?? [];
  const titles = new Map(rows.map((c) => [c.code, c.title]));
  const place = (code: string, title?: string | null) => title || titles.get(code) || code;
  const options: Found[] = [];
  if (parts.length > 0) {
    const found = rows.filter((c) =>
      holds(c.code, c.business_code, c.title, ...stagesOf(c).map(stageName), ...businessStatuses(c, flow), ...Object.entries(c.fields).map(([key, value]) => (typeof value === "boolean" ? null : startFieldText(flow, key, value)))),
    );
    found.sort((a, b) => Number(holds(b.title)) - Number(holds(a.title))); // a name says it best; else the newest first, as they came
    for (const c of found.slice(0, EACH))
      options.push({ key: `case:${c.code}`, label: place(c.code, c.title), group: [flow.case_label, c.code, stageName(stagesOf(c)[0])].filter(Boolean).join(" · "), art: <CityPhoto city={cityIn(c)} of={c.code} />, to: casePath(c.code) });
    // an answer to older words may still be there: only what holds these
    const others = more.data?.cases.filter((c) => holds(c.code, c.business_code, c.title) && !found.some((f) => f.code === c.code)) ?? [];
    for (const c of others.slice(0, Math.max(0, EACH - found.length)))
      options.push({ key: `case:${c.code}`, label: c.title || c.code, group: [flows.find((f) => f.key === c.flow)?.case_label, c.code].filter(Boolean).join(" · "), art: <CityPhoto of={c.code} />, to: casePath(c.code) });
    const tasks = new Map([...(mine.data?.rows ?? []), ...(team.data?.rows ?? [])].map((t) => [t.id, t]));
    for (const t of [...tasks.values()].filter((t) => holds(taskName(t), t.case_code, t.business_code, titles.get(t.case_code))).sort(byUrgency).slice(0, EACH))
      options.push({ key: `task:${t.id}`, label: taskName(t), group: `Task · ${place(t.case_code)}`, art: <ClipboardCheck size={18} aria-hidden />, to: taskPath(t) });
    for (const p of more.data?.people.filter((p) => holds(p.name)) ?? [])
      options.push({ key: `person:${p.id}`, label: p.name, group: `Person · last on ${place(p.case_code, p.case_title)}`, art: <UserRound size={18} aria-hidden />, to: casePath(p.case_code) });
    for (const d of more.data?.documents.filter((d) => holds(d.name, d.label, d.case_code, d.business_code, d.case_title)) ?? [])
      options.push({ key: `file:${d.id}`, label: d.label, group: `Document · ${place(d.case_code, d.case_title)}`, art: <FileText size={18} aria-hidden />, to: `${casePath(d.case_code)}?tab=documents` });
  }
  const settled = parts.length > 0 && words.trim().toLowerCase() === asked && !more.isFetching && !cases.isPending;
  const many = flow.case_label_plural.toLowerCase();
  return (
    <PhotoFiles value={photoUrl}>
      <SearchBar
        label={`Find ${many}, tasks, people and documents`}
        hint={`Find anything: ${many}, tasks, people, documents`}
        menu="What it found"
        value={words}
        onChange={setWords}
        onClear={() => setWords("")}
        options={options}
        onPick={(key) => {
          const to = options.find((o) => o.key === key)?.to;
          if (to) void navigate(to);
        }}
        found={settled && options.length === 0 ? (cases.data?.truncated ? `Nothing found. Older ${many} are searched by name and code only.` : "Nothing found") : undefined}
      />
      {more.isError && parts.length > 0 && (
        <Text size="xs" mt={6}>
          {`People, documents and older ${many} couldn't be searched just now.`}
        </Text>
      )}
    </PhotoFiles>
  );
}
