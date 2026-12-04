import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { menuPosition, reduceActionMenu, type MenuState } from "./action-menu.tsx";

describe("reduceActionMenu", () => {
  it("closes on Escape and on an outside click without selecting", () => {
    const open: MenuState = { open: true, index: 1 };
    const escaped = reduceActionMenu(open, { type: "escape" });
    assert.equal(escaped.state.open, false);
    assert.equal(escaped.select, undefined);
    const outside = reduceActionMenu(open, { type: "outside" });
    assert.equal(outside.state.open, false);
    assert.equal(outside.select, undefined);
  });

  it("selects once on Enter and ignores a second Enter after close", () => {
    const chosen = reduceActionMenu({ open: true, index: 2 }, { type: "enter" });
    assert.equal(chosen.select, 2);
    assert.equal(chosen.state.open, false);
    const again = reduceActionMenu(chosen.state, { type: "enter" });
    assert.equal(again.select, undefined);
    assert.equal(again.state.open, false);
  });
});

describe("menuPosition", () => {
  it("keeps the menu inside the viewport at the right edge", () => {
    const box = menuPosition(
      { top: 10, right: 1280, bottom: 42, left: 1248 },
      { width: 180, height: 120 },
      { width: 1280, height: 800 },
    );
    assert.equal(box.left, 1092);
    assert.ok(box.left >= 8);
    assert.ok(box.left + 180 <= 1280 - 8);
  });
});
