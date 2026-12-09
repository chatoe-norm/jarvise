import { useEffect, useState, type ReactNode } from "react";
import {
  Pagination,
  PaginationContent,
  PaginationItem,
  PaginationNext,
  PaginationPrevious,
} from "@/components/ui/pagination";
import { cn } from "@/lib/utils";

export const PAGE_SIZES = [10, 25, 50] as const;

export type DataColumn<T> = {
  id: string;
  header: string;
  cell: (row: T) => ReactNode;
  numeric?: boolean;
};

export type TableWindow = {
  page: number;
  pageCount: number;
  from: number;
  to: number;
  start: number;
  text: string;
};

/** Client-side window. Page is clamped into range. `text` is `แสดง a–b จาก n`. */
export function tableWindow(total: number, page: number, pageSize: number): TableWindow {
  const size = Math.max(1, pageSize);
  const pageCount = total === 0 ? 1 : Math.ceil(total / size);
  const safe = total === 0 ? 1 : Math.min(Math.max(1, page), pageCount);
  const from = total === 0 ? 0 : (safe - 1) * size + 1;
  const to = total === 0 ? 0 : Math.min(safe * size, total);
  return {
    page: safe,
    pageCount,
    from,
    to,
    start: total === 0 ? 0 : (safe - 1) * size,
    text: `แสดง ${from}–${to} จาก ${total}`,
  };
}

export function DataTable<T>({
  columns,
  rows,
  rowKey,
  emptyText,
  pageResetKey = "",
}: {
  columns: DataColumn<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  emptyText: string;
  pageResetKey?: string;
}) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);

  useEffect(() => {
    setPage(1);
  }, [pageResetKey]);

  if (rows.length === 0) {
    return <p className="text-sm text-[var(--color-muted)]">{emptyText}</p>;
  }

  const view = tableWindow(rows.length, page, pageSize);
  const slice = rows.slice(view.start, view.start + pageSize);

  function changePageSize(next: number) {
    setPageSize(next);
    setPage(tableWindow(rows.length, page, next).page);
  }

  return (
    <div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="text-xs text-[var(--color-muted)]">
            <tr className="border-b border-[var(--color-border)]">
              {columns.map((column) => (
                <th
                  key={column.id}
                  className={cn(
                    "whitespace-nowrap py-2 pr-3 font-medium",
                    column.numeric && "tabular-nums",
                  )}
                >
                  {column.header}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {slice.map((row) => (
              <tr
                key={rowKey(row)}
                data-row-key={rowKey(row)}
                className="border-b border-[var(--color-border)]/60"
              >
                {columns.map((column) => (
                  <td
                    key={column.id}
                    className={cn("py-3 pr-3 align-top", column.numeric && "tabular-nums")}
                  >
                    {column.cell(row)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-[var(--color-muted)]">{view.text}</p>
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-2 text-xs text-[var(--color-muted)]">
            แถว
            <select
              className="rounded-md border border-[var(--color-border)] bg-transparent px-2 py-1.5 text-sm text-[var(--color-foreground)]"
              value={pageSize}
              onChange={(event) => changePageSize(Number(event.target.value))}
            >
              {PAGE_SIZES.map((size) => (
                <option key={size} value={size}>
                  {size}
                </option>
              ))}
            </select>
          </label>
          <Pagination className="mx-0 w-auto justify-end">
            <PaginationContent>
              <PaginationItem>
                <PaginationPrevious
                  disabled={view.page <= 1}
                  onClick={() => setPage(view.page - 1)}
                />
              </PaginationItem>
              <PaginationItem>
                <span className="px-2 text-xs text-[var(--color-muted)]">
                  {view.page} / {view.pageCount}
                </span>
              </PaginationItem>
              <PaginationItem>
                <PaginationNext
                  disabled={view.page >= view.pageCount}
                  onClick={() => setPage(view.page + 1)}
                />
              </PaginationItem>
            </PaginationContent>
          </Pagination>
        </div>
      </div>
    </div>
  );
}
