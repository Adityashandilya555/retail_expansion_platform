// The Rehearsal tab (#359) of a client that isn't live yet: one self-contained section per concern, stacked.
// Members (the cast, the test password of #358, "Open the app as") is the first, then sample sites (#360), the connector answers (#364),
// the rehearsal outbox (#361), the versions and log (#362), and last Release to client (#363).
import { ActionIcon, Anchor, Button, Checkbox, Code, CopyButton, Group, List, Modal, NativeSelect, NumberInput, Stack, Switch, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError } from "@zm/ui";
import { Plus, X } from "lucide-react";
import { useState, type FormEvent } from "react";
import { StepChecks, useChecks, type Go, type Place } from "./Checks";
import { Outbox } from "./Outbox";
import { onWeb } from "./Preview";
import { RehearsalConnectors } from "./RehearsalConnectors";
import { RehearsalVersions } from "./RehearsalLog";
import { api, must } from "./session";

type Member = components["schemas"]["UserOut"];
type Batch = components["schemas"]["PastImport"];
type Keyed = { key: string; name: string };
type Held = { department: string; level: number; region: string | null };
type Org = { departments: (Keyed & { levels: { n: number; name?: string }[] })[]; roles?: Keyed[]; regions?: Keyed[] };

/** The client app's sign-in with the workspace code and the member's email filled in. */
export function openAs(workspaceCode: string, email: string): string {
  return onWeb(`/?${new URLSearchParams({ workspace: workspaceCode, email }).toString()}`);
}

/** `go` opens the section of the client page where a check that stops Release is fixed (issue 542). */
export function RehearsalTab({ clientId, workspaceCode, go }: { clientId: string; workspaceCode: string; go: Go }) {
  return (
    <Stack gap="xl">
      <Members clientId={clientId} workspaceCode={workspaceCode} />
      <SampleSites clientId={clientId} workspaceCode={workspaceCode} />
      <RehearsalConnectors clientId={clientId} />
      <Outbox clientId={clientId} />
      <RehearsalVersions clientId={clientId} />
      <Release clientId={clientId} go={go} />
    </Stack>
  );
}

function message(e: unknown, fallback: string) {
  return e instanceof Error && e.message !== "Request failed" ? e.message : fallback;
}

function Members({ clientId, workspaceCode }: { clientId: string; workspaceCode: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const key = ["rehearsal-members", clientId];
  const members = useQuery({ queryKey: key, queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/members", path)) });
  const [casting, setCasting] = useState(false);
  const [adding, setAdding] = useState(false);

  async function cast() {
    setCasting(true);
    try {
      queries.setQueryData(key, await must(api.POST("/owner/clients/{client_id}/rehearsal/cast", path)));
    } catch (e) {
      notifyError(message(e, "Couldn't create the cast."));
      await queries.invalidateQueries({ queryKey: key }); // a refusal may come after some have been retired
    } finally {
      setCasting(false);
    }
  }

  const rows = members.data ?? [];
  return (
    <Stack gap="sm" id="members" tabIndex={-1}>
      <Group justify="space-between">
        <Title order={2} size="h3">
          Members
        </Title>
        <Group gap="xs">
          <Button variant="default" onClick={() => setAdding(true)}>
            Add a member
          </Button>
          <Button loading={casting} onClick={() => void cast()}>
            Create the cast
          </Button>
        </Group>
      </Group>
      <Text size="sm">The cast is one test member for each department level, region approver and role of the draft. Creating it again adds who is missing and retires the test members it made that the draft no longer needs; those you added stay.</Text>
      <TestPassword clientId={clientId} />
      <DataTable
        caption="Rehearsal members"
        rows={rows}
        rowKey={(m) => m.id}
        loading={members.isPending}
        error={members.isError ? "Couldn't load the members." : null}
        onRetry={() => void members.refetch()}
        emptyText="No members yet: create the cast."
        columns={[
          { key: "name", header: "Name", sortValue: (m) => m.name },
          { key: "email", header: "Email", render: (m) => <Code>{m.email}</Code> },
          {
            key: "level",
            header: "Department and level",
            render: (m) => m.memberships.map((x) => `${x.department} L${x.level}${x.region ? ` · ${x.region}` : ""}`).join(", ") || "—",
          },
          { key: "roles", header: "Role", render: (m) => [...m.roles, ...(m.is_client_admin ? ["client admin"] : [])].join(", ") || "—" },
          {
            key: "open",
            header: "Client app",
            align: "right",
            render: (m) => (
              <Button component="a" href={openAs(workspaceCode, m.email)} target="_blank" rel="noopener" variant="default" size="compact-sm" aria-label={`Open the app as ${m.name}`}>
                Open the app as
              </Button>
            ),
          },
        ]}
      />
      <AddMember clientId={clientId} members={rows} opened={adding} onClose={() => setAdding(false)} onAdded={() => void queries.invalidateQueries({ queryKey: key })} />
    </Stack>
  );
}

/** #360: sample sites through the import path, each batch with Undo; a real sheet goes through the client app's Import. */
export function SampleSites({ clientId, workspaceCode }: { clientId: string; workspaceCode: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const key = ["rehearsal-sites", clientId];
  const batches = useQuery({ queryKey: key, queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/sites", path)) });
  const draft = useQuery({ queryKey: ["draft", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft", path)) });
  const members = useQuery({
    queryKey: ["rehearsal-members", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/members", path)),
  });
  const flows = (draft.data?.workflow.flows ?? []) as Keyed[];
  const admin = members.data?.find((m) => m.is_client_admin);
  const [flow, setFlow] = useState("");
  const [count, setCount] = useState<number | string>(20);
  const [adding, setAdding] = useState(false);
  const [undoing, setUndoing] = useState<string | null>(null);
  const picked = flows.find((f) => f.key === flow) ?? flows[0];
  const n = Number(count) || 0;

  async function add() {
    if (!picked) return;
    setAdding(true);
    try {
      await must(api.POST("/owner/clients/{client_id}/rehearsal/sites", { ...path, body: { flow: picked.key, count: n } }));
      void queries.invalidateQueries({ queryKey: key });
    } catch (e) {
      notifyError(message(e, "Couldn't add the sample cases."));
    } finally {
      setAdding(false);
    }
  }

  async function undo(b: Batch) {
    setUndoing(b.id);
    try {
      await must(api.POST("/owner/clients/{client_id}/rehearsal/sites/{import_id}/undo", { params: { path: { client_id: clientId, import_id: b.id } } }));
      void queries.invalidateQueries({ queryKey: key });
    } catch (e) {
      notifyError(message(e, "Couldn't undo the batch."));
    } finally {
      setUndoing(null);
    }
  }

  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Sample sites
      </Title>
      <Text size="sm">
        Believable cases at mixed stages on the latest release, started by the test client admin through the import path: their steps land in the members&apos;
        inboxes. Undo removes a batch from the app and the engine.
        {admin && (
          <>
            {" "}
            For a real sheet,{" "}
            <Anchor href={openAs(workspaceCode, admin.email)} target="_blank" rel="noopener">
              open the app as {admin.name}
            </Anchor>{" "}
            and use Import.
          </>
        )}
      </Text>
      <Group align="flex-end" gap="xs">
        <NativeSelect label="Flow" value={picked?.key ?? ""} onChange={(e) => setFlow(e.currentTarget.value)} data={flows.map((f) => ({ value: f.key, label: f.name }))} />
        <NumberInput label="How many" min={1} max={50} w={110} value={count} onChange={setCount} />
        <Button loading={adding} disabled={!picked || n < 1 || n > 50} onClick={() => void add()}>
          Add {n} sample {picked?.name ?? "cases"}
        </Button>
      </Group>
      <DataTable
        caption="Sample batches"
        rows={batches.data ?? []}
        rowKey={(b) => b.id}
        loading={batches.isPending}
        error={batches.isError ? "Couldn't load the sample batches." : null}
        onRetry={() => void batches.refetch()}
        emptyText="No sample cases yet"
        columns={[
          { key: "file_name", header: "Batch", render: (b) => b.file_name },
          {
            key: "imported",
            header: "Cases",
            render: (b) => `${b.imported} of ${b.total}${b.failed ? ` (${b.failed} failed)` : ""}`,
          },
          {
            key: "status",
            header: "Status",
            render: (b) => (b.status === "undone" ? "Undone" : "Added"),
          },
          {
            key: "created_at",
            header: "Created",
            render: (b) => new Date(b.created_at).toLocaleString(),
          },
          {
            key: "undo",
            header: "Undo",
            align: "right",
            render: (b) =>
              b.status === "undone" ? null : (
                <Button variant="default" size="compact-sm" loading={undoing === b.id} onClick={() => void undo(b)} aria-label={`Undo ${b.file_name}`}>
                  Undo
                </Button>
              ),
          },
        ]}
      />
    </Stack>
  );
}

/** #358: the one password every rehearsal member signs in with; a new one replaces it for all of them. */
function TestPassword({ clientId }: { clientId: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const key = ["rehearsal-password", clientId];
  const current = useQuery({ queryKey: key, queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/password", path)), gcTime: 0 });
  const [pending, setPending] = useState(false);

  async function renew() {
    setPending(true);
    try {
      queries.setQueryData(key, await must(api.POST("/owner/clients/{client_id}/rehearsal/password", path)));
    } catch (e) {
      notifyError(message(e, "Couldn't make a new test password."));
    } finally {
      setPending(false);
    }
  }

  const password = current.data?.password;
  return (
    <Group justify="space-between" wrap="nowrap">
      <Text size="sm">
        {password ? (
          <>
            Test password <Code>{password}</Code>: every member signs in with it. A new password replaces it for all of them.
          </>
        ) : (
          "Set a test password before creating the cast: every member signs in with it."
        )}
      </Text>
      <Group gap="xs" wrap="nowrap">
        {password && (
          <CopyButton value={password}>
            {({ copied, copy }) => (
              <Button variant="default" onClick={copy}>
                {copied ? "Copied" : "Copy"}
              </Button>
            )}
          </CopyButton>
        )}
        <Button variant="default" loading={pending} onClick={() => void renew()}>
          {password ? "New password" : "Set a password"}
        </Button>
      </Group>
    </Group>
  );
}

function AddMember({
  clientId,
  members,
  opened,
  onClose,
  onAdded,
}: {
  clientId: string;
  members: Member[];
  opened: boolean;
  onClose: () => void;
  onAdded: () => void;
}) {
  const path = { params: { path: { client_id: clientId } } };
  const draft = useQuery({ queryKey: ["draft", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft", path)), enabled: opened });
  const org = draft.data?.workflow.org as Org | undefined;
  const [name, setName] = useState("");
  // null until the owner changes it: one membership in the draft's first department
  const [edited, setHeld] = useState<Held[] | null>(null);
  const [roles, setRoles] = useState<string[]>([]);
  const [manager, setManager] = useState("");
  const [admin, setAdmin] = useState(false);
  const [pending, setPending] = useState(false);
  const departments = org?.departments ?? [];
  const first = departments[0];
  const held = edited ?? (first ? [{ department: first.key, level: first.levels[0]?.n ?? 1, region: null }] : []);
  const unused = departments.find((d) => !held.some((h) => h.department === d.key));
  const none = { value: "", label: "None" };
  const set = (i: number, change: Partial<Held>) => setHeld(held.map((h, j) => (j === i ? { ...h, ...change } : h)));

  async function submit(e: FormEvent) {
    e.preventDefault();
    setPending(true);
    try {
      const body = { name, memberships: held, roles, manager: manager || null, admin };
      await must(api.POST("/owner/clients/{client_id}/rehearsal/members", { ...path, body }));
      onAdded();
      setName("");
      setHeld(null);
      setRoles([]);
      setAdmin(false);
      onClose();
    } catch (err) {
      notifyError(message(err, "Couldn't add the member."));
    } finally {
      setPending(false);
    }
  }

  return (
    <Modal opened={opened} onClose={onClose} title="Add a member">
      <form onSubmit={(e) => void submit(e)}>
        <Stack gap="sm">
          <TextInput label="Name" description="Their email is made from it." required value={name} onChange={(e) => setName(e.currentTarget.value)} />
          <Stack gap={4}>
            <Text size="sm" fw={500}>
              Departments
            </Text>
            <Text size="xs" c="dimmed">
              One level in each department they belong to. Someone who only holds a role needs none.
            </Text>
            {held.map((h, i) => {
              const dept = departments.find((d) => d.key === h.department);
              const label = dept?.name ?? h.department;
              return (
                <Group key={i} gap="xs" wrap="nowrap" align="flex-end">
                  <NativeSelect
                    aria-label={i === 0 ? "Department" : `Department ${i + 1}`}
                    value={h.department}
                    onChange={(e) => {
                      const to = departments.find((d) => d.key === e.currentTarget.value);
                      set(i, { department: e.currentTarget.value, level: to?.levels[0]?.n ?? 1 });
                    }}
                    data={departments.filter((d) => d.key === h.department || !held.some((x) => x.department === d.key)).map((d) => ({ value: d.key, label: d.name }))}
                  />
                  <NativeSelect
                    aria-label={i === 0 ? "Level" : `Level in ${label}`}
                    value={String(h.level)}
                    onChange={(e) => set(i, { level: Number(e.currentTarget.value) })}
                    data={(dept?.levels ?? []).map((l) => ({ value: String(l.n), label: `L${l.n}${l.name ? ` · ${l.name}` : ""}` }))}
                  />
                  {!!org?.regions?.length && (
                    <NativeSelect
                      aria-label={i === 0 ? "Region" : `Region in ${label}`}
                      value={h.region ?? ""}
                      onChange={(e) => set(i, { region: e.currentTarget.value || null })}
                      data={[none, ...org.regions.map((r) => ({ value: r.key, label: r.name }))]}
                    />
                  )}
                  <ActionIcon variant="subtle" color="gray" size="lg" aria-label={`Remove ${label}`} onClick={() => setHeld(held.filter((_, j) => j !== i))}>
                    <X size={16} strokeWidth={1.5} aria-hidden />
                  </ActionIcon>
                </Group>
              );
            })}
            {unused && (
              <Group>
                <Button
                  variant="subtle"
                  leftSection={<Plus size={14} strokeWidth={1.5} aria-hidden />}
                  onClick={() => setHeld([...held, { department: unused.key, level: unused.levels[0]?.n ?? 1, region: null }])}
                >
                  Add department
                </Button>
              </Group>
            )}
          </Stack>
          {!!org?.roles?.length && (
            <Checkbox.Group label="Roles" value={roles} onChange={setRoles}>
              <Group gap="md" mt={4}>
                {org.roles.map((r) => (
                  <Checkbox key={r.key} value={r.key} label={r.name} />
                ))}
              </Group>
            </Checkbox.Group>
          )}
          <NativeSelect label="Manager" value={manager} onChange={(e) => setManager(e.currentTarget.value)} data={[none, ...members.map((m) => ({ value: m.id, label: m.name }))]} />
          <Checkbox label="Client admin" description="Sees Admin and Import in the client app." checked={admin} onChange={(e) => setAdmin(e.currentTarget.checked)} />
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" loading={pending} disabled={!held.length && !roles.length}>
              Add
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
}

/** Release to client (#363): the confirmation counts what goes; the worker then purges it and makes the client live. */
export function Release({ clientId, go }: { clientId: string; go: Go }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState<string[]>([]); // lists whose imported rows go too (#736)
  const [next, setNext] = useState<Place | null>(null); // opened once the dialog is gone and has given back the focus
  const preview = useQuery({
    queryKey: ["release-preview", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/release/preview", path)),
    enabled: open,
    staleTime: 0,
  });
  const p = preview.data;
  // issue 539: what stops the published release; one that couldn't load doesn't block, Release checks again
  const checks = useChecks(clientId, "release", open);
  const found = checks.data?.checks ?? [];

  async function release() {
    setBusy(true);
    try {
      // the client page goes on from here: stage releasing, the release step in its provisioning list
      queries.setQueryData(["client", clientId], await must(api.POST("/owner/clients/{client_id}/release", { ...path, body: { delete_lists: deleting } })));
      setOpen(false);
    } catch (e) {
      notifyError(message(e, "Couldn't release the client."));
      await queries.invalidateQueries({ queryKey: ["checks", clientId] });
    } finally {
      setBusy(false);
    }
  }

  const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
  const kept = (p?.lists ?? []).filter((l) => l.imported || l.typed);
  const empty = (p?.lists ?? []).filter((l) => l.compulsory && !l.typed_active && (deleting.includes(l.key) || !l.imported_active));
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Release to client
      </Title>
      <Group justify="space-between" wrap="nowrap" align="flex-start">
        <Text size="sm" maw={560}>
          When the rehearsal is done: everything it made is deleted, from the engine, the database and the files, and the client goes live. Then the people you
          add get real invites.
        </Text>
        <Button color="red" variant="light" onClick={() => {
            setDeleting([]); // every opening starts from keeping them all
            setOpen(true);
          }}>
          Release…
        </Button>
      </Group>
      <Modal
        opened={open}
        onClose={() => setOpen(false)}
        onExitTransitionEnd={() => {
          if (next) go(next);
          setNext(null);
        }}
        title="Release to client?"
      >
        <Stack gap="sm">
          {p ? (
            <>
              <Text size="sm">This deletes, for good:</Text>
              <List size="sm" spacing={4}>
                <List.Item>{count(p.users, "test user", "test users")};</List.Item>
                {p.cases.map((v) => (
                  <List.Item key={v.version}>
                    {count(v.cases, "case", "cases")} on v{v.version};
                  </List.Item>
                ))}
                <List.Item>{count(p.instances, "running process", "running processes")} in the engine, with their history;</List.Item>
                <List.Item>
                  {count(p.imports, "import", "imports")} and {count(p.list_rows, "list row", "list rows")} of samples, undone imports and test people;
                </List.Item>
                <List.Item>{count(p.notifications, "notification", "notifications")};</List.Item>
                <List.Item>
                  {count(p.schedule_runs, "schedule run", "schedule runs")} and {count(p.date_rule_runs, "date rule run", "date rule runs")}.
                </List.Item>
              </List>
              {kept.length > 0 && (
                <>
                  <Text size="sm">Data lists:</Text>
                  <List size="sm" spacing={4}>
                    {kept.map((l) => {
                      const goes = deleting.includes(l.key);
                      const off = l.imported - l.imported_active;
                      return (
                        <List.Item key={l.key}>
                          {l.imported > 0 && (
                            <>
                              {l.label}: {goes ? "delete" : "keep"} {l.imported} from {l.files.join(", ")}
                              {off > 0 && ` (${off} switched off)`}
                              <Switch
                                size="sm"
                                my={4}
                                label={`Delete the imported rows of ${l.label}`}
                                checked={goes}
                                onChange={(e) => setDeleting(e.currentTarget.checked ? [...deleting, l.key] : deleting.filter((k) => k !== l.key))}
                              />
                            </>
                          )}
                          {l.typed > 0 && (
                            <Text size="sm">
                              {l.label}: keep {l.typed} typed by hand
                              {l.typed_rows.length > 0 &&
                                ` (${l.typed_rows.join("; ")}${l.typed > l.typed_rows.length ? `; and ${l.typed - l.typed_rows.length} more` : ""})`}
                            </Text>
                          )}
                        </List.Item>
                      );
                    })}
                  </List>
                </>
              )}
              {empty.map((l) => (
                <Text key={l.key} size="sm">
                  {l.label} will have no rows to pick, and a compulsory field picks from it: that form can&apos;t be sent until the client adds some.
                </Text>
              ))}
              <Text size="sm">The releases, the draft and the client's settings stay, and the next Publish carries on from them.</Text>
            </>
          ) : (
            <Text size="sm">{preview.isError ? "Couldn't count what the rehearsal made." : "Counting what the rehearsal made…"}</Text>
          )}
          {checks.isPending && <Text size="sm">Checking whether the client is ready…</Text>}
          {checks.isError && <Text size="sm">Couldn&apos;t check whether the client is ready. Release checks again, and stops if it can&apos;t.</Text>}
          <StepChecks
            clientId={clientId}
            step="release"
            checks={found}
            go={(to) => {
              setNext(to);
              setOpen(false);
            }}
          />
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOpen(false)}>
              Cancel
            </Button>
            <Button color="red" loading={busy} disabled={!p || checks.isFetching || found.some((c) => c.stops)} onClick={() => void release()}>
              Release
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}
