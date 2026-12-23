import { Alert, Box, Button, Checkbox, Group, Skeleton, Stack, Table, Text, UnstyledButton, VisuallyHidden } from "@mantine/core";
import { ArrowDown, ArrowUp, ArrowUpDown } from "lucide-react";
import { useMemo, useState, type KeyboardEvent, type ReactNode } from "react";
import { useViewTransition } from "./motion";
import { TONE_COLORS } from "./theme";

const SKELETON_ROWS = 3;

/** The keys of rows this table has never shown before (S3-37): what a refetch brought in. Every key
 * the table has shown is remembered while it's mounted, so rows a search or filter hid and then
 * shows again don't flash. Empty while there are no rows to show (loading, error) and for the first
 * rows, so a page's first load doesn't flash. */
function useArrived(keys: string[] | null): Set<string> {
  const joined = keys?.join("\n") ?? null;
  const [state, setState] = useState(() => ({ joined, seen: keys ? new Set(keys) : null, arrived: new Set<string>() }));
  if (keys && joined !== state.joined) {
    const { seen } = state;
    setState({
      joined,
      seen: new Set([...(seen ?? []), ...keys]),
      arrived: new Set(seen ? keys.filter((k) => !seen.has(k)) : []),
    });
  } else if (!keys && state.joined !== null) {
    setState({ ...state, joined: null });
  }
  return state.arrived;
}

export type Column<T> = {
  key: string;
  header: string;
  /** Cell content; defaults to `String(row[key])`. */
  render?: (row: T) => ReactNode;
  /** Makes the column sortable. */
  sortValue?: (row: T) => string | number;
  align?: "left" | "right";
};

export type Sort = { key: string; dir: "ascending" | "descending" } | null;

/** `rows` in the order of a sorted column; as they came without one. DataTable sorts with it, and so does a view of
 * the same rows that isn't a table (case_table's cards). */
export function sortRows<T>(rows: T[], columns: Column<T>[], sort: Sort): T[] {
  const value = sort && columns.find((c) => c.key === sort.key)?.sortValue;
  if (!value) return rows;
  const factor = sort.dir === "ascending" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const x = value(a);
    const y = value(b);
    return factor * (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y)));
  });
}

/** Rows picked with a checkbox each (S3-56), by `rowKey`; the header's checkbox picks the rows shown. */
export type Selection = { selected: string[]; onChange: (keys: string[]) => void; label?: (row: unknown) => string };

/** Pages the server sends (S3-56): `page` of `total` rows, `perPage` a page. */
export type Paging = { page: number; total: number; perPage: number; onPageChange: (page: number) => void };

/** A thin Mantine Table: sortable columns, clickable rows, loading/empty/error states; optionally rows picked with
 * checkboxes and pages of a longer list. */
export function DataTable<T>({
  caption,
  columns,
  rows,
  rowKey,
  onRowClick,
  loading = false,
  error = null,
  onRetry,
  emptyText = "Nothing here yet",
  selection,
  paging,
}: {
  /** Names the table. */
  caption: ReactNode;
  columns: Column<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  onRowClick?: (row: T) => void;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  emptyText?: string;
  /** Checkboxes to pick rows, e.g. to deactivate several at once. */
  selection?: Selection;
  /** Server pages: the rows are one page of `paging.total`. */
  paging?: Paging;
}) {
  const [sort, setSort] = useState<Sort>(null);
  const arrived = useArrived(loading || error ? null : rows.map(rowKey));
  const transition = useViewTransition();
  // a row opens a page: the old one cross-fades into it
  const open = onRowClick && ((row: T) => transition(() => onRowClick(row)));

  const sorted = useMemo(() => sortRows(rows, columns, sort), [rows, columns, sort]);

  const toggle = (key: string) =>
    setSort((s) => (s?.key === key && s.dir === "ascending" ? { key, dir: "descending" } : { key, dir: "ascending" }));

  const onRowKey = (event: KeyboardEvent, row: T) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      open?.(row);
    }
  };

  const width = columns.length + (selection ? 1 : 0);
  const fullRow = (content: ReactNode) => (
    <Table.Tr>
      <Table.Td colSpan={width}>{content}</Table.Td>
    </Table.Tr>
  );
  const shownKeys = sorted.map(rowKey);
  const picked = new Set(selection?.selected ?? []);
  const allPicked = shownKeys.length > 0 && shownKeys.every((k) => picked.has(k));
  const somePicked = shownKeys.some((k) => picked.has(k));
  const pickAll = () =>
    selection?.onChange(allPicked ? [...picked].filter((k) => !shownKeys.includes(k)) : [...new Set([...picked, ...shownKeys])]);
  const pickOne = (key: string) => selection?.onChange(picked.has(key) ? [...picked].filter((k) => k !== key) : [...picked, key]);
  const pages = paging ? Math.max(1, Math.ceil(paging.total / paging.perPage)) : 1;

  // the keyboard scrolls a wide table from a control inside it; a table without one takes the focus itself
  const viewportProps = selection || onRowClick || columns.some((c) => c.sortValue) ? undefined : { tabIndex: 0 };
  const table = (
    // a table wider than its place shows its scrollbar, so nobody misses the columns past the edge
    <Table.ScrollContainer minWidth={480} scrollAreaProps={{ type: "auto", offsetScrollbars: "x", viewportProps }}>
      <Table captionSide="top">
        <Table.Caption ta="start" fw={600} c="var(--mantine-color-text)">
          {caption}
        </Table.Caption>
        <Table.Thead>
          <Table.Tr>
            {selection && (
              <Table.Th w={40}>
                <Checkbox aria-label="Select all rows shown" checked={allPicked} indeterminate={somePicked && !allPicked} onChange={pickAll} disabled={loading || !!error} />
              </Table.Th>
            )}
            {columns.map((c) => {
              const dir = sort?.key === c.key ? sort.dir : undefined;
              const SortIcon = dir === "ascending" ? ArrowUp : dir === "descending" ? ArrowDown : ArrowUpDown;
              return (
                <Table.Th key={c.key} ta={c.align} style={{ whiteSpace: "nowrap" }} aria-sort={c.sortValue ? (dir ?? "none") : undefined}>
                  {c.sortValue ? (
                    <UnstyledButton onClick={() => toggle(c.key)} fw={600} fz="sm" mih={24}>
                      <Group gap={4} wrap="nowrap" justify={c.align === "right" ? "flex-end" : "flex-start"}>
                        {c.header}
                        <SortIcon size={14} strokeWidth={1.5} aria-hidden />
                      </Group>
                    </UnstyledButton>
                  ) : (
                    c.header
                  )}
                </Table.Th>
              );
            })}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {loading
            ? // rows shaped like the table's own, announced once
              Array.from({ length: SKELETON_ROWS }, (_, i) => (
                <Table.Tr key={i}>
                  {selection && <Table.Td />}
                  {columns.map((c, j) => (
                    <Table.Td key={c.key} ta={c.align}>
                      <Box role={i + j === 0 ? "status" : undefined}>
                        <Skeleton height={12} my={4} width={j === 0 ? "70%" : "50%"} ml={c.align === "right" ? "auto" : undefined} />
                        {i + j === 0 && <VisuallyHidden>Loading…</VisuallyHidden>}
                      </Box>
                    </Table.Td>
                  ))}
                </Table.Tr>
              ))
            : error
              ? fullRow(
                  <Alert color={TONE_COLORS.error} variant="light" role="alert">
                    <Group justify="space-between">
                      <Text size="sm">{error}</Text>
                      {onRetry && (
                        <Button size="xs" variant="light" color={TONE_COLORS.error} onClick={onRetry}>
                          Retry
                        </Button>
                      )}
                    </Group>
                  </Alert>,
                )
              : sorted.length === 0
                ? fullRow(
                    <Text size="sm" c="dimmed" ta="center" py="md">
                      {emptyText}
                    </Text>,
                  )
                : sorted.map((row) => (
                    <Table.Tr
                      key={rowKey(row)}
                      className={arrived.has(rowKey(row)) ? "zm-flash" : undefined}
                      data-flash={arrived.has(rowKey(row)) || undefined}
                      onClick={open ? () => open(row) : undefined}
                      onKeyDown={onRowClick ? (e) => onRowKey(e, row) : undefined}
                      tabIndex={onRowClick ? 0 : undefined}
                      style={onRowClick ? { cursor: "pointer" } : undefined}
                    >
                      {selection && (
                        // a click on the checkbox picks the row; it doesn't open it
                        <Table.Td onClick={(e) => e.stopPropagation()} onKeyDown={(e) => e.stopPropagation()}>
                          <Checkbox aria-label={`Select ${selection.label?.(row) ?? rowKey(row)}`} checked={picked.has(rowKey(row))} onChange={() => pickOne(rowKey(row))} />
                        </Table.Td>
                      )}
                      {columns.map((c) => (
                        <Table.Td key={c.key} ta={c.align}>
                          {c.render ? c.render(row) : String((row as Record<string, unknown>)[c.key] ?? "")}
                        </Table.Td>
                      ))}
                    </Table.Tr>
                  ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
  if (!paging) return table;
  // the same tree with one page or many, so the table isn't remounted (its sort kept) when a pager appears
  return (
    <Stack gap="sm">
      {table}
      {pages > 1 && (
      <Group justify="space-between" gap="sm">
        <Text size="sm" c="dimmed">
          {`${(paging.page - 1) * paging.perPage + 1}–${Math.min(paging.page * paging.perPage, paging.total)} of ${paging.total}`}
        </Text>
        <Group gap="xs">
            {/* Previous and Next, not Mantine's Pagination: its page buttons would cost the app's JS budget */}
            <Button variant="default" size="xs" disabled={paging.page <= 1} onClick={() => paging.onPageChange(paging.page - 1)}>
              Previous page
            </Button>
            <Button variant="default" size="xs" disabled={paging.page >= pages} onClick={() => paging.onPageChange(paging.page + 1)}>
              Next page
            </Button>
          </Group>
      </Group>
      )}
    </Stack>
  );
}
