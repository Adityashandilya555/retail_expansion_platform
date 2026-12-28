// `/app/admin/limits` (issue 494): the numbers the platform owner lets the client's admins change with no publish, e.g.
// from which amount the CFO approves too. A change counts for the cases that start from then on, and is logged.
import { Alert, Button, Group, Modal, NumberInput, Stack, Text, Textarea } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { currencySymbol, DataTable, dateFormat, moneyFormat, numberFormat, PageHeader, usesLakh, type Column } from "@zm/ui";
import { Pencil } from "lucide-react";
import { useState, type FormEvent } from "react";
import { must, save, type Errors } from "./People";
import { api } from "./session";

type LimitOut = components["schemas"]["LimitOut"];
type LimitChangeOut = components["schemas"]["LimitChangeOut"];

/** A limit's number as the client writes it: `₹10,00,000`, `12.5%`, `40`. */
function said(n: number, type: LimitOut["type"]): string {
  if (type === "currency") return moneyFormat({ minimumFractionDigits: 0, maximumFractionDigits: 2 }).format(n);
  return numberFormat({ maximumFractionDigits: 6 }).format(n) + (type === "percent" ? "%" : "");
}

const bounds = (l: LimitOut) =>
  l.min !== null && l.max !== null
    ? `${said(l.min, l.type)} to ${said(l.max, l.type)}`
    : l.min !== null
      ? `At least ${said(l.min, l.type)}`
      : l.max !== null
        ? `At most ${said(l.max, l.type)}`
        : "Any";

export function Limits() {
  const queries = useQueryClient();
  const found = useQuery({ queryKey: ["admin", "limits"], queryFn: () => must(api.GET("/app/admin/limits")) });
  const [changing, setChanging] = useState<LimitOut | null>(null);
  const [value, setValue] = useState<number | string>("");
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<Errors>({});
  const [busy, setBusy] = useState(false);
  const limits = found.data?.limits ?? [];
  const typeOf = (key: string) => limits.find((l) => l.key === key)?.type ?? "number";

  function open(l: LimitOut) {
    setChanging(l);
    setValue(l.value);
    setReason("");
    setErrors({});
  }

  /** `to`: the new value; null: the published one again. */
  async function send(l: LimitOut, to: number | null) {
    setBusy(true);
    const failed = await save(
      api.PUT("/app/admin/limits/{key}", { params: { path: { key: l.key } }, body: { value: to, seen: l.value, reason: reason.trim() || null } }).then(({ error }) => (error ? { error } : { data: true })),
    );
    setBusy(false);
    await queries.invalidateQueries({ queryKey: ["admin", "limits"] });
    // refused at a field: said there; for another reason (changed meanwhile): it was told, and the page shows it now
    if (failed && Object.keys(failed).length > 0) return setErrors(failed);
    setChanging(null);
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!changing) return;
    if (typeof value !== "number") return setErrors({ "/value": "Required" });
    void send(changing, value);
  }

  const columns: Column<LimitOut>[] = [
    {
      key: "label",
      header: "Limit",
      render: (l) => (
        <Stack gap={0}>
          <Text size="sm">{l.label}</Text>
          {l.help && (
            <Text size="xs" c="dimmed">
              {l.help}
            </Text>
          )}
        </Stack>
      ),
    },
    { key: "value", header: "Now", align: "right", render: (l) => said(l.value, l.type), sortValue: (l) => l.value },
    { key: "published", header: "Published", align: "right", render: (l) => said(l.published, l.type) },
    { key: "bounds", header: "Allowed", render: bounds },
    {
      key: "change",
      header: "Change",
      align: "right",
      render: (l) => (
        <Button variant="subtle" size="xs" leftSection={<Pencil size={14} aria-hidden />} onClick={() => open(l)} aria-label={`Change ${l.label}`}>
          Change
        </Button>
      ),
    },
  ];
  const changes: Column<LimitChangeOut>[] = [
    { key: "at", header: "When", render: (c) => dateFormat({ day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" }).format(new Date(c.at)), sortValue: (c) => c.at },
    { key: "label", header: "Limit" },
    { key: "old", header: "From", align: "right", render: (c) => said(c.old, typeOf(c.key)) },
    { key: "new", header: "To", align: "right", render: (c) => (c.new === null ? "The published value" : said(c.new, typeOf(c.key))) },
    { key: "by_name", header: "By", render: (c) => c.by_name ?? "Someone who has left" },
    { key: "reason", header: "Why", render: (c) => c.reason ?? "" },
  ];

  return (
    <Stack gap="md">
      <PageHeader title="Limits" description="The numbers your workflow decides with that you can change yourself. A change counts for cases started from then on; cases already running keep the limit they started with." />
      <DataTable
        caption="Limits"
        columns={columns}
        rows={limits}
        rowKey={(l) => l.key}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the limits." : null}
        onRetry={() => void found.refetch()}
        emptyText="Your workflow has no limits you can change here. Ask for one in a change request."
      />
      {(found.data?.changes.length ?? 0) > 0 && <DataTable caption="Changes" columns={changes} rows={found.data?.changes ?? []} rowKey={(c) => String(c.id)} />}
      <Modal opened={changing !== null} onClose={() => setChanging(null)} title={`Change ${changing?.label ?? ""}`}>
        {changing && (
          <form onSubmit={submit}>
            <Stack gap="sm">
              <Alert variant="light">Cases that are already running keep {said(changing.value, changing.type)}, or the limit they started with.</Alert>
              <NumberInput
                label="New limit"
                description={`Allowed: ${bounds(changing)}`}
                required
                value={value}
                onChange={setValue}
                error={errors["/value"]}
                prefix={changing.type === "currency" ? currencySymbol() : undefined}
                suffix={changing.type === "percent" ? "%" : undefined}
                thousandSeparator=","
                thousandsGroupStyle={usesLakh() ? "lakh" : "thousand"}
                data-autofocus
              />
              <Textarea label="Why" description="Shown in the list of changes" value={reason} error={errors["/reason"]} onChange={(e) => setReason(e.currentTarget.value)} maxLength={500} autosize minRows={2} />
              <Group justify="space-between">
                {changing.changed ? (
                  <Button variant="subtle" disabled={busy} onClick={() => void send(changing, null)}>
                    {/* the same number now, but the next publish moves it again */}
                    {changing.value === changing.published ? "Follow the published value" : `Back to ${said(changing.published, changing.type)}`}
                  </Button>
                ) : (
                  <span />
                )}
                <Button type="submit" loading={busy}>
                  Change limit
                </Button>
              </Group>
            </Stack>
          </form>
        )}
      </Modal>
    </Stack>
  );
}
