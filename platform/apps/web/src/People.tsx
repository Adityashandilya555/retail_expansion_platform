// `/app/admin/people` (S2-23): the client admin invites people, sets their department and level and
// deactivates them. A fixed route of the shell for client admins, not an agent-configured page (D19).
// An invite answers its one-time link (#169), shown once to copy: email may not be set up.
// A membership the live release retired stays until someone removes it (issue 333): it saves unchanged with a new one, so
// people left in a dropped department are reassigned in one save; Unassigned lists those with no live membership.
import { ActionIcon, Alert, Button, Drawer, Group, Modal, MultiSelect, NativeSelect, SegmentedControl, Select, Stack, Text, TextInput } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components, Problem } from "@zm/api-client";
import { DataTable, dayText, InviteLink, notifyError, PageHeader, StatusPill, TONE_COLORS, type StatusTone } from "@zm/ui";
import { Plus, X } from "lucide-react";
import { useState, type FormEvent } from "react";
import { useSearchParams } from "react-router";
import { api } from "./session";
import { caseNouns } from "./nouns";

type UserOut = components["schemas"]["UserOut"];
type InviteOut = components["schemas"]["InviteOut"];
type Membership = components["schemas"]["Membership"];
type Department = components["schemas"]["Department"];
type Region = components["schemas"]["Region"];
type Role = components["schemas"]["Role"];
type PeopleSettings = components["schemas"]["PeopleSettings"];
type Filter = UserOut["status"] | "all" | "unassigned";
/** JSON Pointer → message, from the API's 409 or 422 (`/email`, `/memberships/0`, …). */
export type Errors = Record<string, string>;

/** #510: a role whose holders see the cases of the region they hold it for. */
const byRegion = (r: Role): boolean => typeof r.sees === "object" && r.sees !== null && "region_from" in r.sees;

const STATUS: Record<UserOut["status"], [StatusTone, string]> = {
  invited: ["queued", "Invited"],
  active: ["done", "Active"],
  deactivated: ["closed", "Deactivated"],
};
const FILTERS = [
  { value: "all", label: "All" },
  { value: "invited", label: "Invited" },
  { value: "active", label: "Active" },
  { value: "deactivated", label: "Deactivated" },
  { value: "unassigned", label: "Unassigned" },
];

/** Issue 333: who the Unassigned filter lists, people not deactivated with no membership in the live release. */
export function unassigned(users: UserOut[]): UserOut[] {
  return users.filter((u) => u.unassigned && u.status !== "deactivated");
}

/** The same department and level as a retired membership the person holds: kept as it is, it saves (issue 333). */
const sameAs = (a: Membership, b: Membership) => a.department === b.department && a.level === b.level;

/** #332: in no department of the live release, or in one a release retired ("Needs a department"). */
export function needsDepartment(user: UserOut): boolean {
  return Boolean(user.unassigned) || user.memberships.some((m) => m.retired);
}

/** A membership as saved: the `retired` flag is the API's reading, never sent back. */
const asSaved = ({ department, level, scope, region }: Membership): Membership => ({ department, level, scope, region });

/** The people column's flags (#332): the badge and the release that last moved them. */
function MoveFlags({ user }: { user: UserOut }) {
  return (
    <>
      {needsDepartment(user) && <StatusPill tone="warning">Needs a department</StatusPill>}
      {user.moved_in != null && (
        <Text size="xs" c="dimmed">
          Moved by release v{user.moved_in}
        </Text>
      )}
    </>
  );
}

export async function must<T>(call: Promise<{ data?: T; error?: Problem }>): Promise<T> {
  const { data, error } = await call;
  if (data === undefined) throw new Error(error?.detail ?? "Request failed");
  return data;
}

/** Sends a change: null once saved, else the per-field errors (empty when it notified instead). */
export async function save(call: Promise<{ data?: unknown; error?: Problem }>): Promise<Errors | null> {
  try {
    const { data, error } = await call;
    if (data !== undefined) return null;
    if (error?.errors?.length) return Object.fromEntries(error.errors.map((e) => [e.path, e.message]));
    notifyError(error?.detail ?? "Couldn't save the change.");
  } catch {
    notifyError("Can't reach Z-Matrix right now. Check your connection and try again.");
  }
  return {};
}

/** One department and level per row, from the published org; a region too when the client set
 * regions (issue 256). */
function MembershipsInput({
  departments,
  regions = [],
  value,
  onChange,
  errors,
  retired = [],
}: {
  departments: Department[];
  regions?: Region[];
  value: Membership[];
  onChange: (value: Membership[]) => void;
  errors: Errors;
  /** Memberships the person holds that the live release retired (issue 333). */
  retired?: Membership[];
}) {
  const set = (i: number, change: Partial<Membership>) => onChange(value.map((m, j) => (j === i ? { ...m, ...change } : m)));
  const free = departments.filter((d) => !value.some((m) => m.department === d.key));
  const next = free[0];
  return (
    <Stack gap="xs">
      <Text size="sm" fw={500}>
        Departments
      </Text>
      {value.length === 0 && (
        <Text size="sm" c="dimmed">
          No department yet.
        </Text>
      )}
      {value.map((m, i) => {
        const dept = departments.find((d) => d.key === m.department);
        const label = dept?.name ?? m.department; // a department a later release dropped: the API says so on save
        const options = departments.filter((d) => d === dept || free.includes(d));
        const gone = retired.some((r) => sameAs(r, m));
        const levels = dept?.levels.map((l) => ({ value: String(l.n), label: `L${l.n} · ${l.name}` })) ?? [];
        return (
          <Stack key={i} gap={2}>
            <Group align="flex-start" wrap="nowrap" gap="xs">
              <NativeSelect
                flex={1}
                aria-label={`Department ${i + 1}`}
                value={m.department}
                onChange={(e) => set(i, { department: e.currentTarget.value, level: 1 })}
                error={errors[`/memberships/${i}`]}
                data={[...(dept ? [] : [{ value: m.department, label }]), ...options.map((d) => ({ value: d.key, label: d.name }))]}
              />
              <NativeSelect
                aria-label={`Level in ${label}`}
                value={String(m.level)}
                onChange={(e) => set(i, { level: Number(e.currentTarget.value) })}
                data={levels.some((l) => l.value === String(m.level)) ? levels : [...levels, { value: String(m.level), label: `L${m.level}` }]}
              />
              {regions.length > 0 && (
                <NativeSelect
                  aria-label={`Region in ${label}`}
                  value={m.region ?? ""}
                  onChange={(e) => set(i, { region: e.currentTarget.value || null })}
                  error={errors[`/memberships/${i}/region`]}
                  data={[{ value: "", label: "No region" }, ...regions.map((r) => ({ value: r.key, label: r.name }))]}
                />
              )}
              <ActionIcon variant="subtle" color="gray" size="lg" aria-label={`Remove ${label}`} onClick={() => onChange(value.filter((_, j) => j !== i))}>
                <X size={16} strokeWidth={1.5} aria-hidden />
              </ActionIcon>
            </Group>
            {gone && (
              <Group gap="xs">
                <StatusPill tone="warning">Not in the live release</StatusPill>
                <Text size="xs" c="dimmed">
                  {`Kept until you remove it: open steps of ${caseNouns().many} still on an older release stay theirs.`}
                </Text>
              </Group>
            )}
          </Stack>
        );
      })}
      {next && (
        <Group>
          <Button
            variant="subtle"
            leftSection={<Plus size={14} strokeWidth={1.5} aria-hidden />}
            onClick={() => onChange([...value, { department: next.key, level: next.levels[0]?.n ?? 1, scope: "own" }])}
          >
            Add department
          </Button>
        </Group>
      )}
    </Stack>
  );
}

/** The one-time link an invite answered, or a new password link (issue 711), on this app; none in a rehearsal (#358). */
function SentLink({ invite }: { invite: InviteOut }) {
  if (!invite.invite_path || !invite.invite_expires_at) {
    return <Text size="sm">Added as a test user: they can sign in now with this workspace's test password.</Text>;
  }
  return (
    <InviteLink
      label={invite.status === "active" ? "Password link" : undefined}
      url={window.location.origin + invite.invite_path}
      expiresAt={invite.invite_expires_at}
      emailed={invite.emailed}
    />
  );
}

function InviteForm({ departments, onInvited, onDone }: { departments: Department[]; onInvited: () => void; onDone: () => void }) {
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [memberships, setMemberships] = useState<Membership[]>([]);
  const [errors, setErrors] = useState<Errors>({});
  const [pending, setPending] = useState(false);
  const [sent, setSent] = useState<InviteOut | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setPending(true);
    const call = api.POST("/app/admin/users", { body: { email: email.trim(), name: name.trim(), memberships } });
    const failed = await save(call);
    setPending(false);
    if (failed) return setErrors(failed);
    setSent((await call).data ?? null);
    onInvited();
  }

  if (sent) {
    return (
      <Stack>
        <SentLink invite={sent} />
        <Group justify="flex-end">
          <Button onClick={onDone}>Done</Button>
        </Group>
      </Stack>
    );
  }
  return (
    <form onSubmit={submit} noValidate>
      <Stack>
        <TextInput label="Email" type="email" required autoFocus value={email} onChange={(e) => setEmail(e.currentTarget.value)} error={errors["/email"]} />
        <TextInput label="Name" required value={name} onChange={(e) => setName(e.currentTarget.value)} error={errors["/name"]} />
        <MembershipsInput departments={departments} value={memberships} onChange={setMemberships} errors={errors} />
        <Group justify="flex-end">
          <Button type="submit" loading={pending}>
            Send invite
          </Button>
        </Group>
      </Stack>
    </form>
  );
}

function EditPerson({
  user,
  departments,
  regions,
  people,
  selfId,
  onInvited,
  onDone,
}: {
  user: UserOut;
  departments: Department[];
  regions: Region[];
  /** Who may be their manager: everyone else not deactivated (issue 256). */
  people: UserOut[];
  selfId: string;
  onInvited: () => void;
  onDone: () => void;
}) {
  const [memberships, setMemberships] = useState<Membership[]>(() => user.memberships.map(asSaved));
  const retired = user.memberships.filter((m) => m.retired);
  const [manager, setManager] = useState<string | null>(user.reports_to ?? null);
  const managers = people.filter((p) => p.id !== user.id && (p.status !== "deactivated" || p.id === user.reports_to)).map((p) => ({ value: p.id, label: p.name }));
  const [roles, setRoles] = useState(user.roles);
  const released = useQuery({ queryKey: ["roles"], queryFn: () => must(api.GET("/app/admin/roles")) }).data ?? [];
  // roles held but gone from the release stay selectable, so they can be cleared
  const available = [
    ...released.map((r) => ({ value: r.key, label: r.name })),
    ...user.roles.filter((k) => !released.some((r) => r.key === k)).map((k) => ({ value: k, label: `${k} (removed)` })),
  ];
  const [roleRegions, setRoleRegions] = useState<Record<string, string>>(user.role_regions ?? {});
  // #510: a region per held role that sees by region, when the client set regions
  const regional = regions.length > 0 ? released.filter(byRegion) : [];
  const [errors, setErrors] = useState<Errors>({});
  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const [sent, setSent] = useState<InviteOut | null>(null);

  async function patch(body: components["schemas"]["UserPatch"]) {
    setPending(true);
    const failed = await save(api.PATCH("/app/admin/users/{user_id}", { params: { path: { user_id: user.id } }, body }));
    setPending(false);
    setConfirming(false);
    if (failed) return setErrors(failed);
    onDone();
  }

  /** Someone who never accepted: the same invite again, with a new link (the old one stops working).
   * Memberships are left out, so the API keeps the saved ones and unsaved edits stay unsaved. */
  async function resend() {
    setPending(true);
    const call = api.POST("/app/admin/users", { body: { email: user.email, name: user.name } });
    const failed = await save(call);
    setPending(false);
    if (failed) {
      // e.g. a 409 on /email when they accepted meanwhile: the drawer has no email field to show it on
      for (const message of Object.values(failed)) notifyError(message);
      return;
    }
    setSent((await call).data ?? null);
    onInvited();
  }

  /** Issue 711: they choose the password themselves, through a link that works for 24 hours. */
  async function passwordLink() {
    setPending(true);
    const call = api.POST("/app/admin/users/{user_id}/password-link", { params: { path: { user_id: user.id } } });
    const failed = await save(call);
    setPending(false);
    if (!failed) setSent((await call).data ?? null);
  }

  return (
    <Stack>
      <Group justify="space-between">
        <Text size="sm" c="dimmed">
          {user.email}
        </Text>
        <StatusPill tone={STATUS[user.status][0]}>{STATUS[user.status][1]}</StatusPill>
      </Group>
      {user.password_set && (
        <Text size="sm" c="dimmed">
          New password set on {dayText(user.password_set.at)}
          {user.password_set.link_from ? `, link from ${user.password_set.link_from}` : ", with a link they asked for"}
        </Text>
      )}
      {sent && <SentLink invite={sent} />}
      {needsDepartment(user) && (
        <Alert color={TONE_COLORS.warning} title="Needs a department">
          {retired.length > 0
            ? `${retired.map((m) => `${departments.find((d) => d.key === m.department)?.name ?? m.department} L${m.level}`).join(", ")} isn't in the live release. `
            : "They're in no department yet. "}
          Give them their department and level below, then save; remove the old one once nobody needs it.
        </Alert>
      )}
      {user.moved_in != null && (
        <Text size="sm" c="dimmed">
          Moved by release v{user.moved_in}
        </Text>
      )}
      <MembershipsInput departments={departments} regions={regions} value={memberships} onChange={setMemberships} errors={errors} retired={retired} />
      <Select
        label="Manager"
        description="Who approves when a step goes to their manager."
        placeholder="No manager"
        searchable
        clearable
        data={managers}
        value={manager}
        onChange={setManager}
        error={errors["/reports_to"]}
      />
      {available.length > 0 && (
        <MultiSelect
          label="Roles"
          data={available}
          value={roles}
          onChange={setRoles}
          error={Object.entries(errors).find(([path]) => path.startsWith("/roles/"))?.[1]}
        />
      )}
      {regional
        .filter((r) => roles.includes(r.key))
        .map((r) => (
          <NativeSelect
            key={r.key}
            label={`${r.name}: region`}
            description="They see this region's cases."
            value={roleRegions[r.key] ?? ""}
            onChange={(e) => {
              const region = e.currentTarget.value;
              setRoleRegions((was) => {
                const next = Object.fromEntries(Object.entries(was).filter(([k]) => k !== r.key));
                return region ? { ...next, [r.key]: region } : next;
              });
            }}
            error={errors[`/role_regions/${r.key}`]}
            data={[{ value: "", label: "No region" }, ...regions.map((g) => ({ value: g.key, label: g.name }))]}
          />
        ))}
      <Group justify="space-between">
        {user.status === "deactivated" ? (
          <Button variant="default" loading={pending} onClick={() => void patch({ status: "active" })}>
            Reactivate
          </Button>
        ) : (
          user.id !== selfId && (
            <Button variant="light" color={TONE_COLORS.error} onClick={() => setConfirming(true)}>
              Deactivate
            </Button>
          )
        )}
        {/* a client admin's invite is the platform owner's to renew (the API answers 403) */}
        {user.status === "invited" && !user.is_client_admin && (
          <Button variant="default" loading={pending} onClick={() => void resend()}>
            Resend invite
          </Button>
        )}
        {/* so is a client admin's password link */}
        {user.status === "active" && !user.is_client_admin && !user.rehearsal && (
          <Button variant="default" loading={pending} onClick={() => void passwordLink()}>
            Make a password link
          </Button>
        )}
        <Button
          ml="auto"
          loading={pending}
          onClick={() =>
            void patch({
              memberships,
              ...(available.length > 0 ? { roles } : {}),
              // only the regions of held roles that see by region now: one a role had before a
              // release changed that would be refused, with no field here to clear it
              ...(regional.length > 0
                ? { role_regions: Object.fromEntries(Object.entries(roleRegions).filter(([k]) => roles.includes(k) && regional.some((r) => r.key === k))) }
                : {}),
              // only a change: leaving it out keeps the manager
              ...(manager !== (user.reports_to ?? null) ? { reports_to: manager } : {}),
            })
          }
        >
          Save
        </Button>
      </Group>
      <Modal opened={confirming} onClose={() => setConfirming(false)} title={`Deactivate ${user.name}?`}>
        <Stack>
          <Text size="sm">They can't sign in any more and drop out of every department's tasks. You can reactivate them later.</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button color={TONE_COLORS.error} loading={pending} onClick={() => void patch({ status: "deactivated" })}>
              Deactivate
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

export function People({ selfId }: { selfId: string }) {
  const queries = useQueryClient();
  // issue 423: Fix in People opens the department and level whose steps no one can take
  const [params, setParams] = useSearchParams();
  const wanted = params.get("department");
  const wantedLevel = Number(params.get("level")) || null;
  const [filter, setFilter] = useState<Filter>("all");
  const [inviting, setInviting] = useState(false);
  const [editing, setEditing] = useState<UserOut | null>(null);
  const users = useQuery({
    queryKey: ["people", filter],
    queryFn: async () =>
      filter === "unassigned"
        ? unassigned(await must(api.GET("/app/admin/users", { params: { query: {} } })))
        : must(api.GET("/app/admin/users", { params: { query: filter === "all" ? {} : { status: filter } } })),
  });
  const departments = useQuery({ queryKey: ["departments"], queryFn: () => must(api.GET("/app/admin/departments")) });
  // issue 256: everyone, for manager names whatever the filter, and the regions and warning
  const everyone = useQuery({ queryKey: ["people", "all"], queryFn: () => must(api.GET("/app/admin/users", { params: { query: {} } })) });
  const settings = useQuery<PeopleSettings>({ queryKey: ["people-settings"], queryFn: () => must(api.GET("/app/admin/people-settings")) });
  const regions = settings.data?.regions ?? [];
  const missing = settings.data?.uses_managers ? settings.data.without_manager : 0;
  const nameOf = new Map((everyone.data ?? []).map((u) => [u.id, u.name]));
  const regionName = new Map(regions.map((r) => [r.key, r.name]));
  const org = departments.data ?? [];
  const names = new Map(org.map((d) => [d.key, d.name]));
  const refresh = () => {
    void queries.invalidateQueries({ queryKey: ["people"] });
    void queries.invalidateQueries({ queryKey: ["people-settings"] });
  };
  const done = () => {
    setInviting(false);
    setEditing(null);
    refresh();
  };

  return (
    <>
      <PageHeader
        title="People"
        description="Invite people, set their department and level, and deactivate them."
        actions={<Button onClick={() => setInviting(true)}>Invite person</Button>}
      />
      {missing > 0 && (
        <Alert mb="md" color={TONE_COLORS.warning} title={missing === 1 ? "1 person has no manager" : `${missing} people have no manager`}>
          A published flow sends approvals to people's managers. Set each person's manager below.
        </Alert>
      )}
      {wanted && (
        <Alert mb="md" color={TONE_COLORS.warning} title={`Steps for ${names.get(wanted) ?? wanted}${wantedLevel ? ` · L${wantedLevel}` : ""} wait for someone`}>
          <Text size="sm">Give someone active this department and level and they can take every one of those steps.</Text>
          <Button mt="xs" variant="default" size="compact-sm" onClick={() => setParams({})}>
            Show everyone
          </Button>
        </Alert>
      )}
      <SegmentedControl mb="md" aria-label="Status" value={filter} onChange={(v) => setFilter(v as Filter)} data={FILTERS} />
      <DataTable
        caption="People"
        rows={(users.data ?? []).filter((u) => !wanted || u.memberships.some((m) => m.department === wanted))}
        rowKey={(u) => u.id}
        onRowClick={setEditing}
        loading={users.isPending}
        error={users.isError ? "Couldn't load the people." : null}
        onRetry={() => void users.refetch()}
        emptyText={filter === "unassigned" ? "Everyone has a department in the live release" : "Nobody here yet"}
        columns={[
          { key: "name", header: "Name", sortValue: (u) => u.name },
          { key: "email", header: "Email" },
          {
            key: "memberships",
            header: "Department and level",
            render: (u) => (
              <Stack gap={4} align="flex-start">
                <span>{u.memberships.map((m) => `${names.get(m.department) ?? m.department} L${m.level}`).join(", ") || "—"}</span>
                <MoveFlags user={u} />
              </Stack>
            ),
          },
          ...(regions.length > 0
            ? [
                {
                  key: "region",
                  header: "Region",
                  render: (u: UserOut) =>
                    [...new Set(u.memberships.flatMap((m) => (m.region ? [regionName.get(m.region) ?? m.region] : [])))].join(", ") || "—",
                },
              ]
            : []),
          { key: "manager", header: "Manager", render: (u) => (u.reports_to ? (nameOf.get(u.reports_to) ?? "—") : "—") },
          { key: "status", header: "Status", render: (u) => <StatusPill tone={STATUS[u.status][0]}>{STATUS[u.status][1]}</StatusPill> },
        ]}
      />
      <Modal opened={inviting} onClose={() => setInviting(false)} title="Invite person">
        <InviteForm departments={org} onInvited={refresh} onDone={() => setInviting(false)} />
      </Modal>
      <Drawer opened={editing !== null} onClose={() => setEditing(null)} position="right" title={editing?.name}>
        {editing && (
          <EditPerson
            key={editing.id}
            user={editing}
            departments={org}
            regions={regions}
            people={everyone.data ?? []}
            selfId={selfId}
            onInvited={refresh}
            onDone={done}
          />
        )}
      </Drawer>
    </>
  );
}
