import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { DataTable, tableWindow, type DataColumn } from "./data-table.tsx";

describe("tableWindow", () => {
  it("describes the first page of ten and a larger page size", () => {
    assert.equal(tableWindow(12, 1, 10).text, "แสดง 1–10 จาก 12");
    assert.equal(tableWindow(12, 1, 25).text, "แสดง 1–12 จาก 12");
    assert.equal(tableWindow(12, 2, 10).text, "แสดง 11–12 จาก 12");
  });

  it("clamps a page that is past the end after the size changes", () => {
    assert.equal(tableWindow(12, 2, 25).page, 1);
    assert.equal(tableWindow(12, 2, 25).text, "แสดง 1–12 จาก 12");
  });
});

describe("DataTable", () => {
  it("shows 10 rows by default and the matching pagination text", () => {
    const rows = Array.from({ length: 12 }, (_, index) => ({ id: `r${String(index + 1).padStart(2, "0")}` }));
    const columns: DataColumn<(typeof rows)[number]>[] = [
      { id: "id", header: "รหัส", cell: (row) => row.id },
    ];
    const html = renderToStaticMarkup(
      createElement(DataTable<(typeof rows)[number]>, {
        columns,
        rows,
        rowKey: (row) => row.id,
        emptyText: "ว่าง",
      }),
    );
    const shown = html.match(/data-row-key="r\d+"/g) ?? [];
    assert.equal(shown.length, 10);
    assert.match(html, /data-row-key="r10"/);
    assert.doesNotMatch(html, /data-row-key="r11"/);
    assert.match(html, /แสดง 1–10 จาก 12/);
  });
});
