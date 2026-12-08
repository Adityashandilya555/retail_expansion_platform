import { Alert, Box, Button, Group, Skeleton, Table, Text, UnstyledButton, VisuallyHidden } from "@mantine/core";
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

type Sort = { key: string; dir: "ascending" | "descending" } | null;

/** A thin Mantine Table: sortable columns, clickable rows, loading/empty/error states. */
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
}: {
  /** Names the table; e.g. a group header (code and stage pill) in task_inbox. */
  caption: ReactNode;
  columns: Column<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  onRowClick?: (row: T) => void;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  emptyText?: string;
}) {
  const [sort, setSort] = useState<Sort>(null);
  const arrived = useArrived(loading || error ? null : rows.map(rowKey));
  const transition = useViewTransition();
  // a row opens a page: the old one cross-fades into it
  const open = onRowClick && ((row: T) => transition(() => onRowClick(row)));

  const sorted = useMemo(() => {
    const column = sort && columns.find((c) => c.key === sort.key);
    if (!sort || !column?.sortValue) return rows;
    const value = column.sortValue;
    const factor = sort.dir === "ascending" ? 1 : -1;
    return [...rows].sort((a, b) => {
      const x = value(a);
      const y = value(b);
      return factor * (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y)));
    });
  }, [rows, columns, sort]);

  const toggle = (key: string) =>
    setSort((s) => (s?.key === key && s.dir === "ascending" ? { key, dir: "descending" } : { key, dir: "ascending" }));

  const onRowKey = (event: KeyboardEvent, row: T) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      open?.(row);
    }
  };

  const fullRow = (content: ReactNode) => (
    <Table.Tr>
      <Table.Td colSpan={columns.length}>{content}</Table.Td>
    </Table.Tr>
  );

  return (
    <Table.ScrollContainer minWidth={480}>
      <Table captionSide="top">
        <Table.Caption>{caption}</Table.Caption>
        <Table.Thead>
          <Table.Tr>
            {columns.map((c) => {
              const dir = sort?.key === c.key ? sort.dir : undefined;
              const SortIcon = dir === "ascending" ? ArrowUp : dir === "descending" ? ArrowDown : ArrowUpDown;
              return (
                <Table.Th key={c.key} ta={c.align} aria-sort={c.sortValue ? (dir ?? "none") : undefined}>
                  {c.sortValue ? (
                    <UnstyledButton onClick={() => toggle(c.key)} fw={600} fz="sm">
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
}
